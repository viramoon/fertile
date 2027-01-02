"""Offline installation, private configuration and host orchestration contracts."""

from configparser import ConfigParser
from contextlib import redirect_stdout
from datetime import date
from io import StringIO
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import fertile_admin as cli
import production_backfill as health
import production_jobs as jobs
import production_policy as policy
import production_service as service
from host_config import Refused, admin_token, initialize, private_dir, read, write
from host_drive import Drive, seal, unseal
from host_setup import Console
from production_jobs import vx_expirations
from production_status import observe

DRIVE = b'[setup]\ntype = drive\nroot_folder_id = test-folder-only\ntoken = {"access_token":"example","refresh_token":"fake-token"}\n'
RESEARCH = dict(
    drive_colab_enabled=True,
    approved_research_data=True,
    research_in="https://drive.google.com/drive/u/1/folders/synthetic-input?usp=sharing",
    research_data="synthetic-pool",
    research_out="synthetic-output",
    colab_account_sha256="b" * 64,
    colab_env="cli-synthetic",
)


def _make_seed_zip(
    source: str,
    *,
    edition: str = "2026-01-01",
    stream_source: str | None = None,
    row_source: str | None = None,
    csv_source: str | None = None,
    schema: str = "macro-seed.v1",
) -> tuple[str, bytes]:
    from io import BytesIO
    from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

    s_src = stream_source or source
    r_src = row_source or s_src
    c_src = csv_source or s_src
    cat = "earnings" if r_src in jobs.FUNDAMENTALS_SOURCES else "macro"
    row = {
        "schema": "macro.v1",
        "source": r_src,
        "series": "SYNTHETIC",
        "measure": "level",
        "period": "2026-01",
        "release_id": f"{edition}-r1",
        "kind": "first",
        "evidence": "published",
        "available_ns": "1767225600000000000",
        "value": "42.50",
        "previous": "42.00",
        "unit": "USD",
        "details": {"category": cat},
    }
    stream_bytes = json.dumps(row, separators=(",", ":"), sort_keys=True).encode() + b"\n"
    stream_sha = hashlib.sha256(stream_bytes).hexdigest()
    pkg = f"{s_src}-{edition}"
    manifest = {
        "schema": schema,
        "edition": edition,
        "rows": 1,
        "streams": {
            s_src: {
                "source": s_src,
                "path": f"streams/{s_src}.jsonl",
                "package": pkg,
                "bytes": len(stream_bytes),
                "rows": 1,
                "counts": {"first": 1},
                "evidence": {"published": 1},
                "sha256": stream_sha,
                "first_ns": "1767225600000000000",
                "last_ns": "1767225600000000000",
                "skipped": {},
            }
        },
    }
    header = "source,package,rows,first_utc,last_utc\n"
    stamp = "2026-01-01T00:00:00Z"
    sources_csv = (header + f"{c_src},{pkg},1,{stamp},{stamp}\n").encode()
    buf = BytesIO()
    with ZipFile(buf, "w", compression=ZIP_DEFLATED) as zf:
        for member, content in (
            (
                "manifest.json",
                json.dumps(manifest, separators=(",", ":"), sort_keys=True).encode(),
            ),
            ("sources.csv", sources_csv),
            (f"streams/{s_src}.jsonl", stream_bytes),
        ):
            info = ZipInfo(member)
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o100600 << 16
            zf.writestr(info, content)
    raw = buf.getvalue()
    return hashlib.sha256(raw).hexdigest(), raw


class MacroInbox(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        private_dir(self.root / "run")
        archive = self.enterContext(patch.object(jobs, "import_module"))
        self.archive = archive.return_value.MacroArchive.return_value
        self.archive.resume.return_value = {"status": "ready"}
        repo = self.archive._open.return_value
        repo.root = private_dir(self.root / "archive")
        repo.active.return_value = None
        self.archive.import_seed.return_value = {"status": "unchanged"}
        self.drive = self.enterContext(patch.object(jobs.subprocess, "run"))
        self.top_listing = b"config/\ndata/\n"

    def paths(self):
        paths = []
        for call in self.drive.call_args_list:
            args = call.args[0]
            self.assertIn("--drive-skip-shortcuts", args)
            self.assertEqual(args[2], self.root / "secrets/setup-rclone.conf")
            paths.extend(str(arg) for arg in args if str(arg).startswith("setup:"))
        return paths

    def status_report(self):
        return json.loads(read(self.root / "run/production/macro-import-status.json"))

    def test_radar_projection_follows_current_checkpoint_and_retires(self):
        from contextlib import closing

        (self.root / "data").mkdir()
        self.archive.source.return_value = "example"
        self.drive.side_effect = lambda args, **_: Mock(
            stdout=self.top_listing if args[args.index("lsf") + 1] == "setup:" else b""
        )
        repo = self.archive._open.return_value
        source = repo.root / "current.sqlite"
        repo.active.return_value = "verified"
        repo.index.return_value = source
        target = self.root / "data/finance-state/macro/projection.sqlite"
        with closing(sqlite3.connect(source)) as db, db:
            db.executescript(
                "CREATE TABLE events(available,recorded,frame);"
                "INSERT INTO events VALUES(1764340200000000000,1764340300000000000,'private');"
                "CREATE TABLE quarantine_receipts(digest); INSERT INTO quarantine_receipts VALUES('private');"
            )
        jobs.macro(self.root)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(b"private", target.read_bytes())
        with closing(sqlite3.connect(target)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 1)
            self.assertEqual(
                db.execute("SELECT count(*) FROM quarantine_receipts").fetchone()[0], 1
            )
        with closing(sqlite3.connect(source)) as db, db:
            db.execute("DELETE FROM events")
        jobs.macro(self.root)
        with closing(sqlite3.connect(target)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 0)
        repo.active.return_value = None
        jobs.macro(self.root)
        self.assertFalse(target.exists())

    def test_exact_names_and_empty_primary_do_not_probe_siblings(self):
        moved = {
            "earnings_archive_analyst_counts",
            "earnings_archive_surprise_pct",
            "earnings_github",
            "earnings_nasdaq",
            "earnings_nasdaq_unpaired_actuals",
            "eps_archive",
            "nasdaq",
            "nasdaq_fields",
            "sec_eps",
            "sec_facts",
            "sec_filings",
            "sec_issuers",
        }
        self.assertEqual(jobs.FUNDAMENTALS_SOURCES, moved)
        for root_entries, prefix, expected_notice in (
            (b"config/\ndata/\n", "setup:data/", None),
            (b"fundamentals/\nmacro/\n", "setup:", "setup_root_data_only"),
        ):
            self.drive.side_effect = lambda args, _top=root_entries, **_: Mock(
                stdout=_top if args[args.index("lsf") + 1] == "setup:" else b""
            )
            for source in sorted(moved | {"nyfed", "sec_other", "nasdaq_fields_2", "earnings"}):
                with self.subTest(prefix=prefix, source=source):
                    self.archive.source.return_value = source
                    self.drive.reset_mock()
                    jobs.macro(self.root)
                    parent = "fundamentals" if source in moved else "macro"
                    self.assertEqual(self.paths(), ["setup:", f"{prefix}{parent}/{source}"])
                    report = self.status_report()
                    self.assertEqual(report["state"], "no_new_packages")
                    self.assertEqual(report["root_notice"], expected_notice)
        self.archive.import_seed.assert_not_called()

    def test_copy_uses_only_the_successfully_listed_folder(self):
        self.archive.source.return_value = "sec_filings"
        for root_entries, prefix in (
            (b"config/\ndata/\n", "setup:data/"),
            (b"fundamentals/\nmacro/\n", "setup:"),
        ):
            for fallback in (False, True):
                with self.subTest(prefix=prefix, fallback=fallback):
                    edition = (
                        f"2026-01-0{'2' if fallback else '1'}"
                        if prefix == "setup:data/"
                        else f"2026-02-0{'2' if fallback else '1'}"
                    )
                    digest, payload = _make_seed_zip("sec_filings", edition=edition)
                    filename = digest + ".zip"
                    primary = f"{prefix}fundamentals/sec_filings"
                    legacy = f"{prefix}macro/sec_filings"
                    selected = legacy if fallback else primary

                    def drive(
                        args,
                        _top=root_entries,
                        _primary=primary,
                        _file=filename,
                        _raw=payload,
                        **_,
                    ):
                        if "lsf" in args:
                            target = args[args.index("lsf") + 1]
                            if target == "setup:":
                                return Mock(stdout=_top)
                            if fallback and target == _primary:
                                raise subprocess.CalledProcessError(3, args)
                            return Mock(stdout=(_file + "\n").encode())
                        self.assertIn("copyto", args)
                        Path(args[args.index("copyto") + 2]).write_bytes(_raw)
                        return Mock()

                    self.drive.reset_mock()
                    self.archive.import_seed.reset_mock()
                    self.drive.side_effect = drive
                    jobs.macro(self.root)
                    self.assertEqual(
                        self.paths(),
                        ["setup:", primary]
                        + ([legacy] if fallback else [])
                        + [selected + "/" + filename],
                    )
                    self.archive.import_seed.assert_called_once()
                    self.assertEqual(self.archive.import_seed.call_args.args[0], "events")
                    self.assertEqual(
                        self.archive.import_seed.call_args.kwargs["archive_sha256"],
                        digest,
                    )
                    report = self.status_report()
                    self.assertEqual(report["state"], "imported")
                    self.assertEqual(report["sources"]["sec_filings"]["legacy_fallback"], fallback)

    def test_missing_both_paths_is_idle_and_not_a_switch_to_another_source(self):
        def missing_subpaths(args, **_):
            if args[args.index("lsf") + 1] == "setup:":
                return Mock(stdout=self.top_listing)
            raise subprocess.CalledProcessError(3, args)

        self.drive.side_effect = missing_subpaths
        self.archive.source.return_value = "nasdaq"
        jobs.macro(self.root)
        self.assertEqual(
            self.paths(),
            ["setup:", "setup:data/fundamentals/nasdaq", "setup:data/macro/nasdaq"],
        )
        self.assertEqual(self.status_report()["state"], "directory_missing")
        self.drive.reset_mock()
        self.archive.source.return_value = "calendar_live"
        jobs.macro(self.root)
        self.assertEqual(self.paths(), ["setup:", "setup:data/macro/calendar_live"])
        self.assertEqual(self.status_report()["state"], "directory_missing")
        self.archive.import_seed.assert_not_called()

    def test_listing_and_download_errors_never_trigger_a_second_directory(self):
        self.archive.source.return_value = "sec_eps"
        folder = "setup:data/fundamentals/sec_eps"
        for code in (1, 4, 5, 7):
            self.drive.reset_mock()

            def fail_listing(args, _code=code, **_):
                if args[args.index("lsf") + 1] == "setup:":
                    return Mock(stdout=self.top_listing)
                raise subprocess.CalledProcessError(_code, "lsf")

            self.drive.side_effect = fail_listing
            with self.assertRaises(subprocess.CalledProcessError):
                jobs.macro(self.root)
            self.assertEqual(self.paths(), ["setup:", folder])
            self.assertEqual(
                self.status_report()["state"],
                "permission_denied" if code == 7 else "transport_error",
            )
        self.drive.reset_mock()
        filename = "a" * 64 + ".zip"
        self.drive.side_effect = [
            Mock(stdout=self.top_listing),
            Mock(stdout=filename.encode()),
            subprocess.CalledProcessError(3, "copyto"),
        ]
        with self.assertRaises(subprocess.CalledProcessError):
            jobs.macro(self.root)
        self.assertEqual(self.paths(), ["setup:", folder, folder + "/" + filename])
        self.archive.import_seed.assert_not_called()


class Production(unittest.TestCase):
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

    def test_dispatch_backlog_counts_only_claimable_jobs(self):
        from production_service import dispatch_backlog

        cfg = dict(ib=False, theta="value")
        db = sqlite3.connect(self.root / "options-v1.sqlite")
        db.execute("CREATE TABLE work(state, next_ns)")
        db.executemany(
            "INSERT INTO work VALUES ('waiting',?)", [(i,) for i in range(391)]
        )
        db.commit()
        db.close()
        for n in (0, 50, 51):
            self.assertEqual(dispatch_backlog(self.root, cfg, self.root, n - 1), n)

    def invoke(self, name, **args):
        return self.app.dispatch(name, args, self.cfg.revision(), self.session)[
            "status"
        ]

    def policy(self, **kw):
        return self.invoke("production", value=dict(policy.DEFAULT, **kw))

    def accounts(self):
        self.invoke(
            "ibkr",
            value=dict(
                mode="paper",
                account="DU" + str(1324),
                username="synthetic",
                password="test login",
            ),
        )
        self.invoke("theta", value="synthetic-only")

    def remote(self):
        write(self.app.drive.path, DRIVE)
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

    def update(self, **kw):
        cfg = policy.current(self.cfg)
        values = {k: cfg[k] for k in policy.DEFAULT}
        return self.invoke("production", value={**values, **kw})

    def cli(self):
        env = self.root / "tools/colab" / RESEARCH["colab_env"]
        env.mkdir(mode=0o700, parents=True)
        (env / "bin").mkdir(mode=0o700)
        (env / "home").mkdir(mode=0o700)
        tool = env / "bin/colab"
        # A real CLI invocation would fail this test.
        tool.write_text("#!/bin/sh\nexit 99\n")
        tool.chmod(0o700)
        return env

    def services(self):
        status = json.loads(read(self.owner.run / "status.json"))
        self.assertEqual(set(status), {"services", "symbols", "storage", "coverage"})
        rows = status["services"]
        for item in rows:
            self.assertEqual(set(item), {"component", "state"})
            self.assertIn(
                item["state"],
                {
                    "disabled",
                    "waiting",
                    "starting",
                    "running",
                    "recovering",
                    "attention",
                    "retrying",
                    "unconfigured",
                },
            )
        states = {s["component"]: s["state"] for s in rows}
        self.assertEqual(len(states), len(rows))
        self.assertEqual(
            set(states),
            {
                "gateway",
                "terminal",
                "drive",
                "universe",
                "radar",
                "ibkr",
                "theta",
                "options",
                "macro",
                "archive",
                "research",
            },
        )
        self.assertNotIn("synthetic", json.dumps(status))
        self.assertNotIn(str(self.root), json.dumps(status))
        return states

    def test_existing_production_config_is_upgraded_in_memory_without_rotation(self):
        self.accounts()
        self.remote()
        old = {
            k: v
            for k, v in policy.current(self.cfg).items()
            if k not in policy.RESEARCH
        }
        old.update(ib_license="existing-ib", theta_license="existing-theta")
        write(self.cfg.production, policy.encode(old))
        ledger = self.owner.ledger / "local-only"
        ledger.write_bytes(b"synthetic ledger")
        initialize(self.secrets, "production", self.log)
        self.assertEqual(policy.current(self.cfg), {**old, **policy.RESEARCH})
        self.assertIs(self.owner.summary()["drive_colab_enabled"], False)
        self.assertEqual(json.loads(read(self.cfg.production)), old)
        form = {k: v for k, v in old.items() if k in policy.DEFAULT}
        with patch("production_policy.secrets.token_hex", side_effect=AssertionError):
            self.invoke("production", value=form)
            self.assertEqual(json.loads(read(self.cfg.production)), old)
            self.update(**RESEARCH)
            self.update(drive_colab_enabled=False, approved_research_data=False)
        self.assertEqual({k: policy.current(self.cfg)[k] for k in old}, old)
        self.assertEqual(ledger.read_bytes(), b"synthetic ledger")
        partial = dict(old, drive_colab_enabled=True)
        with self.assertRaises(Refused):
            self.app.save({"production": partial})
        self.assertEqual(self.key, admin_token(self.secrets))

    def test_research_bindings_are_disjoint_both_ways_and_never_reflected(self):
        self.remote()
        library = DRIVE.replace(b"test-folder-only", b"paper-synthetic")
        self.invoke("library", profile=library.decode())
        before = read(self.cfg.production)
        for key in policy.RESEARCH_FOLDERS:
            for other in (
                "history-only",
                "second-folder",
                "test-folder-only",
                "paper-synthetic",
            ):
                with (
                    self.subTest(key=key, other=other),
                    self.assertRaisesRegex(Refused, "drive_folder"),
                ):
                    self.update(**{**RESEARCH, key: other})
            for other in policy.RESEARCH_FOLDERS:
                if key != other:
                    with self.assertRaisesRegex(Refused, "drive_folder"):
                        self.update(**{**RESEARCH, key: policy.folder(RESEARCH[other])})
        self.assertEqual(before, read(self.cfg.production))
        status = self.update(**RESEARCH)
        cfg = policy.current(self.cfg)
        public = status["production"]
        self.assertIs(public["drive_colab_enabled"], True)
        self.assertEqual(
            public.keys() & policy.RESEARCH.keys(), {"drive_colab_enabled"}
        )
        for key in (
            "primary",
            "backup",
            "key",
            "password",
            "colab_account_sha256",
            "colab_env",
            *policy.RESEARCH_FOLDERS,
        ):
            if cfg[key]:
                self.assertNotIn(cfg[key], json.dumps(status))
        private = policy.materialize(self.cfg, cfg)
        path = private / "research.conf"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        raw = read(path).decode()
        profiles = ConfigParser(interpolation=None)
        profiles.read_string(raw)
        self.assertEqual(
            profiles.sections(), ["research-in", "research-data", "research-out"]
        )
        for key in policy.RESEARCH_FOLDERS:
            profile = profiles[key.replace("_", "-")]
            self.assertEqual(set(profile), {"type", "root_folder_id", "token"})
            self.assertEqual(profile["type"], "drive")
            self.assertEqual(profile["root_folder_id"], policy.folder(RESEARCH[key]))
            self.assertNotIn(cfg[key], read(private / "history.conf").decode())
            for action in ("drive", "library"):
                with self.assertRaisesRegex(Refused, "drive_folder"):
                    self.invoke(
                        action,
                        profile=DRIVE.decode().replace("test-folder-only", cfg[key]),
                    )
        for value in (
            "crypt",
            "password",
            "[setup]",
            "test-folder-only",
            "paper-synthetic",
            cfg["password"],
            cfg["key"],
            cfg["primary"],
            cfg["backup"],
        ):
            if value:
                self.assertNotIn(value, raw)
        self.update(**{k: "" for k in RESEARCH if type(RESEARCH[k]) is str})
        self.assertEqual(cfg, policy.current(self.cfg))
        self.update(drive_colab_enabled=False, approved_research_data=False)
        policy.materialize(self.cfg, policy.current(self.cfg))
        self.assertFalse(path.exists())
        self.assertEqual(read(private / "history.conf").count(b"type = drive"), 2)
        self.assertEqual(read(private / "history.conf").count(b"type = crypt"), 0)

    def setup_exchange(self):
        self.remote()
        return dict(
            research_snapshot=True,
            research_dev="synthetic-dev",
            research_holdout="synthetic-holdout",
            market_requests_enabled=True,
            market_requests_new_history=True,
            market_requests_feedback=True,
            market_requests_in="synthetic-market-in",
            market_requests_out="synthetic-market-out",
            databento=True,
            eq_archive=True,
            eq_unmetered=True,
            eq_start="2024-01-01",
            eq_mini=True,
            eq_cross_device=True,
            eq_definitions="EXAMPLE,XNYS,etf,2024-01-01,,1710000000000000000,d1",
        )

    def test_each_provider_can_receive_market_requests_without_compute(self):
        setup = self.setup_exchange()
        for provider in ("thetadata", "ibkr", "databento"):
            with self.subTest(provider=provider):
                settings = dict(
                    setup,
                    databento=provider == "databento",
                    ib=provider == "ibkr",
                    archive_ib=provider == "ibkr",
                    theta="standard" if provider == "thetadata" else "off",
                    archive_theta=provider == "thetadata",
                    macro_source="",
                    macro_license="",
                    macro_until="",
                    eq_summary=False,
                    eq_mini=True,
                    market_requests_priority=8,
                    market_requests_ttl_days=7,
                )
                view = self.update(**settings)["production"]
                self.assertEqual(
                    [k for k, v in view["market_request_sources"].items() if v],
                    [provider],
                )
                cfg = policy.current(self.cfg)
                private = policy.materialize(self.cfg, cfg)
                spec = json.loads(read(private / "research-snapshot.json"))
                self.assertEqual(set(spec["sources"]), {provider})
                self.assertEqual(spec["market_requests"]["default_priority"], 8)
                self.assertEqual(spec["market_requests"]["default_ttl_days"], 7)
                self.assertFalse(cfg["drive_colab_enabled"])
        for invalid in (
            dict(market_requests_priority=True),
            dict(market_requests_priority=10),
            dict(market_requests_ttl_days=0),
            dict(market_requests_ttl_days=8),
        ):
            with self.assertRaises(Refused):
                self.update(**invalid)

    def test_previous_exchange_folders_upgrade_once_without_a_second_grant(self):
        self.update(**self.setup_exchange())
        values = json.loads(read(self.cfg.production))
        legacy = {
            k.replace("market_requests_", "data_only_"): v
            for k, v in values.items()
            if k not in ("market_requests_priority", "market_requests_ttl_days")
        }
        write(self.cfg.production, policy.encode(legacy))
        cfg = policy.current(self.cfg)
        self.assertEqual(cfg["market_requests_in"], values["market_requests_in"])
        self.assertFalse(
            policy.current(self.cfg, collection_only=True)["market_requests_enabled"]
        )
        self.assertFalse(any(k.startswith("data_only_") for k in cfg))
        self.assertEqual(cfg["market_requests_priority"], 1)
        self.assertEqual(cfg["market_requests_ttl_days"], 1)
        with self.assertRaises(Refused):
            policy.validate(dict(legacy, market_requests_enabled=False))

    def test_pure_data_grants_isolated_from_compute_history_and_execution(self):
        setup = self.setup_exchange()
        before = read(self.cfg.production)
        for bad in (
            dict(research_snapshot=False),
            dict(market_requests_in=setup["research_dev"]),
            dict(market_requests_out=setup["research_holdout"]),
            dict(market_requests_out=setup["market_requests_in"]),
            dict(market_requests_in="history-only"),
            dict(market_requests_out="second-folder"),
            dict(market_requests_out="test-folder-only"),
            dict(market_requests_enabled=False),
        ):
            with self.subTest(fields=bad), self.assertRaises(Refused):
                self.update(**{**setup, **bad})
            self.assertEqual(read(self.cfg.production), before)
        self.update(**setup)
        cfg = policy.current(self.cfg)
        self.assertFalse(cfg["drive_colab_enabled"])
        summary = self.owner.summary()
        self.assertTrue(summary["market_requests_folders"])
        self.assertNotIn("synthetic-market", json.dumps(summary))
        private = policy.materialize(self.cfg, cfg, with_research=False)
        spec = json.loads(read(private / "research-snapshot.json"))
        self.assertEqual(
            spec["market_requests"],
            dict(
                enabled=True,
                new_history=True,
                feedback=True,
                default_priority=1,
                default_ttl_days=1,
                inbox="synthetic-market-in",
                outbox="synthetic-market-out",
            ),
        )
        self.assertTrue(spec["sources"]["databento"]["hosted_colab"])
        profile = read(private / "research-snapshot.conf")
        self.assertEqual(profile.count(b"type = drive"), 4)
        self.assertNotIn(b"type = crypt", profile)
        self.assertNotIn(b"synthetic-market", read(private / "history.conf"))
        self.assertFalse((private / "research.conf").exists())
        self.update(
            market_requests_enabled=False,
            market_requests_new_history=False,
            market_requests_feedback=False,
        )
        private = policy.materialize(self.cfg, policy.current(self.cfg))
        self.assertNotIn(
            "market_requests", json.loads(read(private / "research-snapshot.json"))
        )
        self.assertNotIn(b"[market-", read(private / "research-snapshot.conf"))

    def test_exchange_restore_keeps_bindings_but_revokes_each_opt_in(self):
        setup = self.setup_exchange()
        self.update(**setup)
        name = "fertile-v1-20000101T010000Z-" + "c" * 24 + ".bin"
        password = "synthetic restore only"
        blob = seal(name, self.cfg.export(), password)
        with (
            patch.object(self.app.drive, "listing", return_value=[name]),
            patch.object(self.app.drive, "get", return_value=blob),
        ):
            values, _ = self.app.drive.preview(name, password)
        restored = values["production"]
        for key in policy.DATA_FOLDERS:
            self.assertEqual(restored[key], setup[key])
        for key in (
            "market_requests_enabled",
            "market_requests_new_history",
            "market_requests_feedback",
        ):
            self.assertFalse(restored[key])
        self.assertTrue(policy.current(self.cfg)["market_requests_enabled"])
        policy.validate(restored)

    def test_feedback_alone_does_not_request_market_data_or_compute(self):
        self.remote()
        self.update(
            research_snapshot=True,
            research_dev="synthetic-dev",
            research_holdout="synthetic-holdout",
            market_requests_feedback=True,
            market_requests_in="synthetic-market-in",
            market_requests_out="synthetic-market-out",
        )
        cfg = policy.current(self.cfg)
        self.assertFalse(cfg["databento"] or cfg["drive_colab_enabled"])
        private = policy.materialize(self.cfg, cfg)
        flags = json.loads(read(private / "research-snapshot.json"))["market_requests"]
        self.assertTrue(flags["feedback"])
        self.assertFalse(flags["enabled"] or flags["new_history"])
        self.assertFalse((private / "research.conf").exists())

    def test_request_collection_samples_load_with_hosted_execution_disabled(self):
        self.update(**self.setup_exchange())
        owner = self.owner
        child = Mock()
        child.poll.return_value = None
        with (
            patch("production_service.subprocess.Popen", return_value=child),
            patch("production_service.signal_group"),
            patch("production_service.listening", return_value=False),
            patch("production_service.has_coordinator", side_effect=AssertionError()),
            patch.object(owner.backfill, "sample") as sample,
        ):
            try:
                owner.tick()
                sample.assert_called_once()
                self.assertIn("research-snapshot", owner.jobs)
                self.assertNotIn("drive-colab", owner.jobs)
                self.assertEqual(self.services()["research"], "disabled")
            finally:
                owner.close()

    def test_exchange_summary_rejects_old_or_unscreened_data_and_can_run_without_sdk(
        self,
    ):
        import production_market_requests as market

        run = private_dir(self.root / "run/production")
        with patch.object(market, "process", side_effect=ImportError("missing")):
            stats = market.tick(self.root, {}, None, 0, None)
        self.assertEqual(market.summary(run)["state"], "version")
        for row in (
            dict(stats, checked_at=10),
            dict(stats, raw="hidden"),
            dict(stats, blocked=-1),
        ):
            write(run / "market-requests-status.json", policy.encode(row))
            self.assertEqual(market.summary(run), dict(state="waiting"))
        with patch.object(market, "process", side_effect=OSError("hidden")):
            market.tick(self.root, {}, None, 0, None)
        self.assertEqual(market.summary(run)["state"], "unavailable")
        self.assertNotIn(b"hidden", read(run / "market-requests-status.json"))

    def test_drive_colab_and_snapshot_grants_keep_separate_folders_and_profiles(self):
        self.remote()
        snapshot = dict(
            research_snapshot=True,
            research_dev="synthetic-dev",
            research_holdout="synthetic-holdout",
            ib_cross_device=True,
        )
        before = read(self.cfg.production)
        for key in policy.RESEARCH_FOLDERS:
            for field in ("research_dev", "research_holdout"):
                with (
                    self.subTest(key=key, field=field),
                    self.assertRaisesRegex(Refused, "drive_folder"),
                ):
                    self.update(**{**RESEARCH, **snapshot, field: RESEARCH[key]})
        write(
            self.secrets / "research-dispatcher-rclone.conf",
            b"[research-dev]\nroot_folder_id = synthetic-dev\n"
            b"[research-in]\nroot_folder_id = dispatcher-input\n"
            b"[research-out]\nroot_folder_id = dispatcher-output\n",
        )
        write(
            self.secrets / "research-exchange.conf",
            b"[exchange]\nroot_folder_id = exchange-input\n",
        )
        for forbidden in (
            "dispatcher-input",
            "dispatcher-output",
            "exchange-input",
            "synthetic-dev",
        ):
            with (
                self.subTest(folder=forbidden),
                self.assertRaisesRegex(Refused, "drive_folder"),
            ):
                self.update(**{**RESEARCH, "research_in": forbidden})
        with self.assertRaisesRegex(Refused, "drive_folder"):
            self.update(
                **{
                    **snapshot,
                    "research_dev": "other-dev",
                    "research_holdout": "synthetic-dev",
                }
            )
        self.assertEqual(read(self.cfg.production), before)
        # Only the read-only dev consumer may share the snapshot publisher's dev folder.
        status = self.update(**RESEARCH, **snapshot)
        cfg = policy.current(self.cfg)
        private = policy.materialize(self.cfg, cfg)
        coordinator = read(private / "research.conf").decode()
        snapshots = read(private / "research-snapshot.conf").decode()
        for key in ("research_dev", "research_holdout", *policy.RESEARCH_FOLDERS):
            self.assertNotIn(cfg[key], json.dumps(status))
            self.assertEqual(cfg[key] in coordinator, key in policy.RESEARCH_FOLDERS)
            self.assertEqual(cfg[key] in snapshots, key not in policy.RESEARCH_FOLDERS)
        self.update(drive_colab_enabled=False, approved_research_data=False)
        policy.materialize(self.cfg, policy.current(self.cfg))
        self.assertFalse((private / "research.conf").exists())
        self.assertEqual(read(private / "research-snapshot.conf").decode(), snapshots)

    def test_dispatcher_status_never_masks_drive_coordinator_failure_or_recovery(self):
        for drive, dispatcher, expected in (
            ("disabled", "running", "running"),
            ("running", "attention", "attention"),
            ("attention", "running", "attention"),
            ("retrying", "running", "retrying"),
            ("recovering", "running", "recovering"),
            ("running", "disabled", "running"),
        ):
            detail = dict(
                coverage=[],
                symbols=[],
                storage={},
                research_dispatcher={"status": dispatcher},
            )
            with (
                self.subTest(drive=drive, dispatcher=dispatcher),
                patch.object(self.owner, "schedule", return_value={"research": drive}),
                patch("production_service.observe", return_value=(detail, set())),
            ):
                self.owner.refresh = 0
                self.owner.tick()
                status = json.loads(read(self.owner.run / "status.json"))
                self.assertEqual(
                    status["research_dispatcher"], detail["research_dispatcher"]
                )
                self.assertEqual(
                    status["services"], [dict(component="research", state=expected)]
                )

    def test_plaintext_and_execution_require_approval_and_a_matching_history_source(
        self,
    ):
        self.remote()
        for invalid in (
            dict(approved_research_data=False),
            dict(drive_colab_enabled=1),
            dict(archive_ib=False, archive_theta=False),
            dict(colab_account_sha256="invalid"),
            dict(colab_env="../other"),
            dict(colab_env="/usr/bin"),
            dict(colab_env="bad:bin"),
            dict(research_data=""),
            dict(research_out="https://invalid/folders/synthetic-bad"),
        ):
            with self.subTest(changed=list(invalid)), self.assertRaises(Refused):
                self.update(**{**RESEARCH, **invalid})
        self.assertFalse(self.owner.summary()["drive_colab_enabled"])

    def test_backfill_cpu_load_and_swap_use_checked_integer_units(self):
        self.assertEqual(health.busy_bps((0,) * 8, (1, 0, 0, 2, 0, 0, 0, 0)), 3334)
        self.assertEqual(health.busy_bps((0,) * 8, (0, 0, 0, 0, 8, 0, 0, 1)), 10000)
        for bad in ((0,) * 8, (0,) * 7, (9, 0, 0, -1, 0, 0, 0, 0)):
            with self.assertRaises(ValueError):
                health.busy_bps((0,) * 8, bad)
        mem = "MemTotal: 1024 kB\nMemAvailable: 600 kB\nSwapTotal: 54 kB\nSwapFree: 21 kB\n"
        with patch.object(Path, "read_text", return_value=mem) as source:
            self.assertEqual(health.memory_bytes(), (600 * 1024, 33 * 1024))
            for bad in (mem.split("SwapFree")[0], mem + mem, mem.replace("21", "55")):
                source.return_value = bad
                with self.assertRaises(ValueError):
                    health.memory_bytes()
        with (
            patch.object(Path, "read_bytes", return_value=b"2.13 0.1 0.1"),
            patch.object(os, "sched_getaffinity", return_value={0, 1}),
        ):
            self.assertEqual(health.load_bps(), 10650)

    def test_backfill_replaces_private_snapshot_expires_and_revokes_on_errors(self):
        agent = self.owner.backfill
        path = agent.path
        ticks = [0]
        now = 100

        def cpu():
            ticks[0] += 1
            n = ticks[0]
            return (n, 0, 0, n * 3, 0, 0, 0, 0)

        def sample(ib=True, theta=False):
            agent.sample(self.owner.ledger, self.root / "cache", ibkr=ib, theta=theta)

        with (
            patch.object(health.time, "time", side_effect=lambda: now) as wall,
            patch.object(health.time, "monotonic", side_effect=lambda: now),
            patch.object(health, "cpu_ticks", side_effect=cpu),
            patch.object(health, "memory_bytes", return_value=(2**33, 2**20)),
            patch.object(health, "load_bps", return_value=5100),
            patch.object(health.shutil, "disk_usage", return_value=Mock(free=2**34)),
            patch.object(
                health,
                "delay",
                side_effect=lambda d: 5 if d == self.owner.ledger else 8,
            ),
            patch.object(health, "clock_error", return_value=1) as clock,
        ):
            write(path, b"stale")
            sample()
            self.assertFalse(path.exists())
            now += 10
            sample()
            first = path.lstat()
            self.assertEqual(
                (first.st_uid, first.st_nlink, stat.S_IMODE(first.st_mode)),
                (os.getuid(), 1, 0o600),
            )
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
            self.assertEqual(
                json.loads(read(path)),
                dict(
                    schema="production-backfill.v1",
                    observed=110,
                    valid_until=140,
                    cpu_bps=2500,
                    load_bps=5100,
                    memory=2**33,
                    swap=2**20,
                    disk=2**34,
                    cache_disk=2**34,
                    io_ms=8,
                    clock_error=1,
                    ibkr_ready=True,
                    theta_ready=False,
                ),
            )
            now += 2
            sample()
            self.assertEqual(first.st_ino, path.stat().st_ino)
            sample(False, True)
            self.assertNotEqual(first.st_ino, path.stat().st_ino)
            body = json.loads(read(path))
            self.assertTrue(body["theta_ready"])
            self.assertFalse(body["ibkr_ready"])
            now = body["valid_until"]
            sample(False, True)
            self.assertFalse(path.exists())
            now += 10
            sample()
            self.assertTrue(path.exists())
            now += 10
            clock.side_effect = OSError("no clock")
            sample()
            self.assertFalse(path.exists())
            clock.side_effect = None
            now += 10
            sample()
            now += 10
            wall.side_effect = [now, now + 30]
            sample()
            self.assertFalse(path.exists())
            wall.side_effect = lambda: now
            now += 10
            sample()
            now += 10
            sample()
            self.assertTrue(path.exists())
            now += 10
            with patch(
                "host_config.os.replace", side_effect=OSError("interrupted publish")
            ):
                sample()
            self.assertFalse(path.exists())
            self.assertEqual(list(path.parent.iterdir()), [])
            write(path, b"stale")
            wall.side_effect = OSError("clock unavailable")
            sample()
            self.assertFalse(path.exists())

    def test_research_switch_never_restarts_unified_market_owners(self):
        self.accounts()
        self.remote()
        release = self.root / "candidate"
        signal = release / "finance/python/fertile_finance/data_layer/backfill.py"
        signal.parent.mkdir(parents=True)
        signal.touch()
        self.app.strategy.release = release
        owner = service.Production(self.app)
        self.addCleanup(owner.close)
        self.assertTrue(owner.unified)
        # Begin with recovered ledgers. Cold archive recovery separately
        # stops radar before acquiring the directory lock.
        with sqlite3.connect(owner.ledger / "minutes-v1.sqlite") as db:
            db.executescript("""
                CREATE TABLE handoff(id INTEGER, ib_license TEXT);
                CREATE TABLE listings(until_day);
                CREATE TABLE jobs(day,state,source,actual,archive);
            """)
            db.execute(
                "INSERT INTO handoff VALUES(?, ?)", (1, policy.DEFAULT["ib_license"])
            )
        self.enterContext(patch("production_service.signal_group"))

        def launch(*args, **kwargs):
            process = Mock(options=kwargs)
            process.poll.return_value = None
            return process

        with (
            patch.object(owner, "done", return_value=True),
            patch("production_service.listening", return_value=False) as listening,
            patch("production_service.subprocess.Popen", side_effect=launch),
            patch.object(owner.backfill, "sample") as sample,
            patch.object(owner.backfill, "reset") as reset,
            patch("production_service.has_coordinator", return_value=False),
        ):
            owner.tick()
            listening.return_value = True
            owner.tick()
            reset.assert_called_once()
            running = {
                name: owner.jobs[name].process
                for name in ("radar", "options", "terminal")
            }
            for enabled in (True, False):
                self.update(**(RESEARCH if enabled else policy.RESEARCH))
                owner.tick()
                self.assertEqual(owner.cfg["drive_colab_enabled"], enabled)
                for name, child in running.items():
                    self.assertIsNotNone(child)
                    self.assertIs(child, owner.jobs[name].process)
            self.assertEqual(sample.call_count, 4)
            reset.assert_called_once()

    def test_manual_owner_only_runs_the_unified_sampler(self):
        module = (
            self.root
            / "candidate/finance/python/fertile_finance/data_layer/backfill.py"
        )
        module.parent.mkdir(parents=True)
        module.touch()
        self.app.strategy.release = self.root / "candidate"
        with patch.dict(
            self.app.strategy.settings, {"FERTILE_ENABLE_MARKET_RADAR": "1"}
        ):
            manual = service.Production(self.app)
            self.addCleanup(manual.close)
            self.assertTrue(manual.summary()["manual"])
            with (
                patch.object(manual.thread, "start") as start,
                patch.object(
                    manual.backfill,
                    "sample",
                    side_effect=lambda *a, **kw: manual.shutdown.set(),
                ) as sample,
                patch.object(manual, "job") as job,
            ):
                manual.start()
                start.assert_called_once()
                manual.loop()
                sample.assert_called_once()
                job.assert_not_called()

    def test_coordinator_capability_health_and_failure_do_not_interrupt_collection(
        self,
    ):
        # Exercise the closed v1 contract even after the next version bump.
        self.app.strategy.release = self.root / "legacy-release"
        self.accounts()
        self.remote()
        owner = service.Production(self.app)
        self.addCleanup(owner.close)
        self.assertFalse(owner.unified)
        spawned = []

        def spawn(argv, **kwargs):
            child = Mock(args=list(map(str, argv)), options=kwargs)
            child.poll.return_value = None
            spawned.append(child)
            return child

        with (
            patch("production_service.subprocess.Popen", side_effect=spawn),
            patch("production_service.signal_group") as stop,
            patch("production_service.listening", return_value=False) as listening,
            patch("production_service.has_coordinator", return_value=False) as capable,
            patch.object(owner.backfill, "sample") as sample,
        ):
            owner.tick()
            self.assertEqual(self.services()["research"], "disabled")
            sample.assert_not_called()
            running = owner.jobs
            for name in (
                "resume-ib",
                "resume-theta",
                "install-terminal",
                "install-gateway",
            ):
                running[name].process.poll.return_value = 0
            owner.tick()
            listening.return_value = True
            with sqlite3.connect(owner.ledger / "minutes-v1.sqlite") as db:
                db.executescript("""
                    CREATE TABLE handoff(id INTEGER, ib_license TEXT);
                    CREATE TABLE listings(until_day);
                    CREATE TABLE jobs(day,state,source,actual,archive);
                """)
                db.execute(
                    "INSERT INTO handoff VALUES(?, ?)",
                    (1, policy.DEFAULT["ib_license"]),
                )
            owner.tick()
            self.assertNotIn(
                "FINANCE_BACKFILL_HEALTH", running["options"].process.options["env"]
            )
            terminal = running["terminal"].process
            self.update(**RESEARCH)
            owner.tick()
            self.assertEqual(self.services()["research"], "waiting")
            self.assertNotIn("drive-colab", running)
            self.assertIs(terminal, running["terminal"].process)
            market = {
                name: running[name].process
                for name in ("radar", "options", "archive-ib")
            }
            for name in ("radar", "options"):
                env = market[name].options["env"]
                self.assertEqual(
                    env["FINANCE_BACKFILL_HEALTH"], str(owner.backfill.path)
                )
            self.assertNotIn(
                "FINANCE_BACKFILL_HEALTH", market["archive-ib"].options["env"]
            )
            capable.return_value = True
            owner.tick()
            self.assertEqual(self.services()["research"], "unconfigured")
            self.assertNotIn("drive-colab", running)
            cli = self.cli()
            owner.tick()
            self.assertEqual(self.services()["research"], "starting")
            process = running["drive-colab"].process
            self.assertEqual(process.args[-1], "drive-colab")
            self.assertEqual(process.options["cwd"], str(cli / "home"))
            self.assertEqual(
                set(process.options["env"]), {"PATH", "HOME", "LANG", "FERTILE_ROOT"}
            )
            self.assertNotIn(self.key, str(process.options))
            self.assertNotIn("setup-rclone.conf", str(process.args))
            owner.tick()
            self.assertEqual(self.services()["research"], "running")
            self.assertEqual(
                len([p for p in spawned if p.args[-1] == "drive-colab"]), 1
            )
            self.assertFalse(sample.call_args.kwargs["ibkr"])
            self.assertTrue(
                sample.call_args.kwargs["theta"]
            )  # Pro history needs no radar socket.
            with patch.object(Path, "is_socket", return_value=True):
                owner.tick()
                self.assertTrue(sample.call_args.kwargs["theta"])
                self.assertFalse(sample.call_args.kwargs["ibkr"])
                owner.gateway_status = "running"
                owner.gateway_observed = service.time.monotonic()
                owner.tick()
                self.assertTrue(sample.call_args.kwargs["ibkr"])
                self.assertTrue(sample.call_args.kwargs["theta"])
                owner.errors.add("options")
                owner.tick()
                self.assertTrue(sample.call_args.kwargs["ibkr"])
                self.assertFalse(sample.call_args.kwargs["theta"])
            process.poll.return_value = 1
            owner.tick()
            self.assertEqual(self.services()["research"], "retrying")
            owner.tick()
            self.assertEqual(
                len([p for p in spawned if p.args[-1] == "drive-colab"]), 1
            )
            running["drive-colab"].next = 0
            owner.tick()
            restarted = running["drive-colab"].process
            self.assertIsNot(restarted, process)
            capable.side_effect = RuntimeError("isolated coordinator fault")
            owner.tick()
            self.assertEqual(self.services()["research"], "attention")
            self.assertNotIn("drive-colab", running)
            stop.assert_any_call(restarted, service.signal.SIGTERM)
            for name, child in market.items():
                self.assertIs(running[name].process, child)
            capable.side_effect = None
            owner.tick()
            uncertain = running["drive-colab"].process
            stop.side_effect = PermissionError("not stopped")
            capable.return_value = False
            owner.tick()
            self.assertEqual(self.services()["research"], "attention")
            capable.return_value = True
            owner.tick()
            self.assertIs(running["drive-colab"].process, uncertain)
            self.assertIs(market["options"], running["options"].process)
            stop.side_effect = None
            owner.tick()
            self.assertNotIn("drive-colab", running)
            owner.tick()
            active = running["drive-colab"].process
            active.wait.side_effect = subprocess.TimeoutExpired("synthetic", 0)
            original = read(owner.private / "research.conf")
            self.update(research_data="another-synthetic-pool")
            owner.tick()
            self.assertEqual(self.services()["research"], "recovering")
            self.assertIs(market["options"], running["options"].process)
            self.assertIs(active, running["drive-colab"].process)
            self.assertEqual(read(owner.private / "research.conf"), original)
            active.wait.side_effect = None
            owner.tick()
            owner.tick()
            self.assertIn(
                b"another-synthetic-pool", read(owner.private / "research.conf")
            )
            self.assertIsNot(active, running["drive-colab"].process)
            active = running["drive-colab"].process
            self.update(drive_colab_enabled=False, approved_research_data=False)
            owner.tick()
            stop.assert_any_call(active, service.signal.SIGTERM)
            self.assertEqual(self.services()["research"], "disabled")
            self.assertNotIn("drive-colab", running)
            self.assertIs(terminal, running["terminal"].process)
            self.assertFalse((owner.private / "research.conf").exists())
            for key in ("radar", "options"):
                self.assertNotIn(
                    "FINANCE_BACKFILL_HEALTH", running[key].process.options["env"]
                )
            owner.stop(*running)

    def test_release_grace_is_nonblocking_until_shutdown_and_not_extended_by_retries(
        self,
    ):
        owner = self.owner
        child = Mock()
        child.wait.side_effect = subprocess.TimeoutExpired("synthetic", 0)
        owner.jobs["drive-colab"] = service.Job("drive-colab")
        owner.jobs["drive-colab"].process = child
        with (
            patch("production_service.signal_group") as send,
            patch("production_service.time.monotonic", return_value=100) as clock,
        ):
            owner.stop("drive-colab")
            child.wait.assert_called_once_with(timeout=0)
            self.assertTrue(owner.research_stopping)
            clock.return_value += 95
            owner.stop("drive-colab")
            send.assert_called_once_with(child, service.signal.SIGTERM)
            child.wait.assert_called_with(timeout=0)
            clock.return_value += 6
            child.wait.side_effect = [subprocess.TimeoutExpired("synthetic", 0), 0]
            owner.stop("drive-colab")
            send.assert_called_with(child, service.signal.SIGKILL)
            self.assertFalse(owner.research_stopping)
            self.assertNotIn("drive-colab", owner.jobs)

            for name in ("drive-colab", "radar"):
                owner.jobs[name] = service.Job(name)
                owner.jobs[name].process = Mock()
            release = owner.jobs["drive-colab"].process
            radar = owner.jobs["radar"].process
            owner.request_shutdown()
            owner.stop(*owner.jobs)
            radar.wait.assert_called_once_with(timeout=16)
            self.assertGreaterEqual(release.wait.call_args.kwargs["timeout"], 90)
            self.assertFalse(owner.jobs)

    def test_invalid_optional_grant_or_private_profile_leaves_main_jobs_available(self):
        self.remote()
        self.update(**RESEARCH)
        path = self.secrets / "production.json"
        original = json.loads(read(path))
        invalid = dict(original, colab_env="../unsupported")
        write(path, policy.encode(invalid))
        with (
            patch("production_service.subprocess.Popen") as spawn,
            patch("production_service.signal_group"),
        ):
            spawn.return_value.poll.return_value = None
            self.owner.tick()
            self.assertEqual(self.services()["research"], "attention")
            self.assertTrue(
                {"resume-ib", "resume-theta", "macro"} <= self.owner.jobs.keys()
            )
            self.assertNotIn("drive-colab", self.owner.jobs)
            write(path, policy.encode(original))
            (self.owner.private / "research.conf").symlink_to(self.secrets / "web.env")
            self.owner.tick()
            self.assertEqual(self.services()["research"], "attention")
            self.assertEqual(admin_token(self.secrets), self.key)
            self.assertTrue(
                {"resume-ib", "resume-theta", "macro"} <= self.owner.jobs.keys()
            )
            self.assertNotIn("drive-colab", self.owner.jobs)
            self.owner.stop(*self.owner.jobs)

    def test_private_cli_rejects_writable_or_linked_environment(self):
        self.remote()
        self.update(**RESEARCH)
        cfg = policy.current(self.cfg)
        env = self.cli()
        cli = env / "bin/colab"
        for path, mode in (
            (env, 0o755),
            (env / "home", 0o750),
            (env / "bin", 0o770),
            (cli, 0o777),
        ):
            path.chmod(mode)
            with self.assertRaisesRegex(Refused, "colab"):
                jobs.colab_environment(self.root, cfg)
            path.chmod(0o700)
        cli.rename(env / "another")
        cli.symlink_to(env / "another")
        with self.assertRaisesRegex(Refused, "colab"):
            jobs.colab_environment(self.root, cfg)

    def test_isolated_release_entry_gets_local_paths_and_only_the_authorized_options_source(
        self,
    ):
        self.accounts()
        self.remote()
        env = self.cli()
        (self.root / "data/research").chmod(0o700)
        release = self.root / "release"
        scripts = release / "fertile/scripts"
        scripts.mkdir(parents=True)
        for name in (
            "production_jobs",
            "production_market",
            "production_policy",
            "production_references",
            "production_restore",
            "host_config",
            "host_drive",
            "ibkr_config",
        ):
            shutil.copyfile(REPO / f"scripts/{name}.py", scripts / f"{name}.py")
        self.assertFalse(jobs.has_coordinator(release))
        module = (
            release / "finance/python/fertile_finance/runtime/research/drive_colab.py"
        )
        module.parent.mkdir(parents=True)
        package = module.with_suffix("")
        package.mkdir()
        init = package / "__init__.py"
        init.write_text("# synthetic package")
        self.assertTrue(jobs.has_coordinator(release))
        init.unlink()
        init.symlink_to(scripts / "production_jobs.py")
        self.assertFalse(jobs.has_coordinator(release))
        init.unlink()
        module.write_text("""
import json, os
from pathlib import Path
class Controller:
    def drain(self): pass
def main(argv):
    assert set(os.environ) == {"HOME", "PATH", "LANG"}
    assert Path.cwd() == Path.home() and Path.home().name == "home"
    assert os.environ["PATH"].split(":")[0] == str(Path.home().parent / "bin")
    root = Path(argv[argv.index("--root") + 1])
    (root / "received").write_text(json.dumps(argv))
    return 17
""")
        self.assertTrue(jobs.has_coordinator(release))
        for ib, theta in ((True, False), (False, True), (True, True)):
            self.update(**RESEARCH, archive_ib=ib, archive_theta=theta)
            cfg = policy.current(self.cfg)
            private = policy.materialize(self.cfg, cfg)
            execution = jobs.colab_environment(self.root, cfg)
            with self.subTest(ib=ib, theta=theta):
                result = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        scripts / "production_jobs.py",
                        "drive-colab",
                    ],
                    env=dict(
                        execution, FERTILE_ROOT=str(self.root), WEB_ADMIN_TOKEN=self.key
                    ),
                    cwd=env / "home",
                    capture_output=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 17)
                self.assertEqual(result.stdout + result.stderr, b"")
                args = json.loads((self.root / "data/research/received").read_text())
                expected = [
                    "--root",
                    self.root / "data/research",
                    "--data-root",
                    self.root / "data",
                    "--drive-config",
                    private / "research.conf",
                    "--history-config",
                    private / "history.json",
                    "--health",
                    self.owner.backfill.path,
                    "--colab-account-sha256",
                    RESEARCH["colab_account_sha256"],
                    "--approved-research-data",
                    "--follow",
                ]
                if theta:
                    expected.extend(["--options-config", private / "options.json"])
                self.assertEqual(args, list(map(str, expected)))

    def test_role_entry_and_protected_legacy_upgrade(self):
        record = {"root": str(self.root)}
        cli.check_role(record, "production", self.root)
        with self.assertRaisesRegex(ValueError, "另一角色"):
            cli.check_role(record, "research", self.root)
        with self.assertRaisesRegex(ValueError, "另一角色"):
            cli.check_role(dict(record, role="research"), "production", self.root)
        with self.assertRaisesRegex(ValueError, "其他安装根"):
            cli.check_role(record, "production", self.root / "other")
        with (
            patch.object(
                sys, "argv", ["fertile", "install", "production", "--dry-run"]
            ),
            patch.object(cli.host, "check_os"),
            patch.object(cli, "ROOT_RECORD", self.root / "absent"),
            patch.object(cli.host, "safe_root", return_value=self.root),
            patch.object(cli.host, "ROOT", self.root),
            patch.object(cli, "preflight") as preflight,
            patch.object(os, "umask"),
            patch.object(cli.trx, "PENDING", self.root / "pending"),
            redirect_stdout(self.log),
        ):
            cli.main()
            args = preflight.call_args.args[0]
            self.assertTrue(args.setup and args.with_gateway)
            self.assertFalse(args.from_source)
            self.assertIsNone(args.commit)
        with (
            patch.object(sys, "argv", ["fertile", "install", "research", "--setup"]),
            patch.object(os, "umask"),
            self.assertRaisesRegex(ValueError, "研究机"),
        ):
            cli.main()

    def test_non_tty_login_survives_reinstall_without_exposing_the_key(self):
        self.assertFalse(self.log.getvalue())
        self.accounts()
        before = self.cfg.export()
        initialize(self.secrets, "production", self.log)
        self.assertEqual(self.key, admin_token(self.secrets))
        self.assertEqual(before, self.cfg.export())
        self.assertFalse(self.log.getvalue())
        self.assertEqual(self.app.strategy.source, "replay")
        self.assertFalse(self.app.strategy.auto.exists())
        self.assertFalse(self.app.strategy.local_feed.exists())
        self.assertFalse(self.app.gateway.processes)
        self.assertFalse(self.app.strategy.children)

    def test_no_account_starts_installers_but_no_provider_or_strategy(self):
        with patch("production_service.subprocess.Popen") as spawn:
            self.owner.tick()
            self.owner.monitor()
        self.assertEqual(spawn.call_count, 2)
        self.assertEqual(set(self.owner.jobs), {"install-terminal", "install-gateway"})
        status = read(self.owner.run / "status.json")
        self.assertNotIn(self.key.encode(), status)
        self.assertNotIn(os.fsencode(self.root), status)
        self.assertFalse(self.app.strategy.children)
        services = {s["component"]: s["state"] for s in json.loads(status)["services"]}
        self.assertEqual(services["ibkr"], "unconfigured")
        self.assertEqual(services["theta"], "unconfigured")
        self.assertEqual(services["drive"], "unconfigured")
        self.assertEqual(self.app.status()["production"]["theta"], "off")

    def test_macro_feeds_share_neither_drive_environment_nor_research_status(self):
        self.remote()
        self.cli()
        self.update(
            **RESEARCH,
            research_snapshot=True,
            research_dev="synthetic-dev",
            research_holdout="synthetic-holdout",
            ib_cross_device=True,
        )
        with (
            patch(
                "production_service.production_macro.schedule",
                return_value=("prices", "web"),
            ) as schedule,
            patch("production_service.has_coordinator", return_value=True),
            patch.object(self.owner.backfill, "sample"),
            patch.object(self.owner, "job", return_value="running") as job,
        ):
            self.owner.tick()
            calls = {call.args[0]: call for call in job.call_args_list}
            for name in ("macro", "drive-colab", "research-snapshot"):
                self.assertEqual(calls[name].args[1][-1], name)
            for name in ("prices", "web", "report"):
                call = calls["macro-" + name]
                self.assertEqual(call.args[1][-2:], ["macro-feed", name])
                self.assertEqual(call.args[2], 3600 if name == "report" else 30)
                self.assertEqual(
                    set(call.kwargs["env"]), {"HOME", "PATH", "FERTILE_ROOT"}
                )
            self.assertEqual(self.services()["research"], "running")
            schedule.side_effect = ValueError("unavailable")
            job.reset_mock()
            self.owner.tick()
            self.assertEqual(self.services()["macro"], "attention")
            self.assertEqual(self.services()["research"], "running")
            self.assertFalse(
                any(c.args[0].startswith("macro-") for c in job.call_args_list)
            )

    def test_macro_status_includes_each_source_once_and_keeps_the_highest_priority(
        self,
    ):
        jobs = private_dir(self.root / "macro-jobs")
        labor = private_dir(jobs / "labor")
        prices = private_dir(jobs / "prices")
        write(labor / "health.json", b'{"status":"limited"}')
        with (
            patch(
                "production_service.production_macro.schedule",
                return_value=("labor", "prices"),
            ),
            patch.object(self.owner, "job", return_value="running") as job,
        ):
            self.owner.tick()
            self.assertEqual(self.services()["macro"], "attention")
            sources = [
                c.args[0] for c in job.call_args_list if c.args[0].startswith("macro-")
            ]
            self.assertCountEqual(
                sources, ["macro-labor", "macro-prices", "macro-report"]
            )
            write(prices / "pending", b"1")
            self.owner.tick()
            self.assertEqual(self.services()["macro"], "retrying")
            write(prices / "health.json", b'{"status":"limited"}')
            write(labor / "health.json", b'{"status":"failed"}')
            self.owner.tick()
            self.assertEqual(self.services()["macro"], "retrying")

    def test_macro_schedule_launches_isolated_source_and_reports_persisted_failure(
        self,
    ):
        cfg = {
            "schema": "macro-schedule.v1",
            "web": False,
            "sources": {"labor": {"enabled": True}},
            "events": [],
        }
        write(self.secrets / "macro-schedule.json", json.dumps(cfg).encode())
        folder = private_dir(private_dir(self.root / "macro-jobs") / "labor")
        write(folder / "health.json", b'{"status":"failed"}')
        with patch("production_service.subprocess.Popen") as spawn:
            self.owner.tick()
            jobs = {str(c.args[0][-1]): c for c in spawn.call_args_list}
            self.assertIn("report", jobs)
            command = jobs["labor"]
            self.assertEqual(command.args[0][1:3], ["-I", "-B"])
            self.assertEqual(
                Path(command.args[0][-3]), self.owner.scripts / "production_jobs.py"
            )
            self.assertEqual(command.args[0][-2:], ["macro-feed", "labor"])
            self.assertTrue(command.kwargs["start_new_session"])
            self.assertEqual(
                command.kwargs["env"],
                {
                    "PATH": "/usr/bin:/bin",
                    "HOME": str(self.root),
                    "FERTILE_ROOT": str(self.root),
                },
            )
        status = json.loads(read(self.owner.run / "status.json"))
        services = {s["component"]: s["state"] for s in status["services"]}
        self.assertEqual(services["macro"], "retrying")
        self.assertEqual(services["archive"], "retrying")
        self.assertNotIn("labor", str(status))

    def test_permissions_and_disk_budget_cannot_be_inferred_or_supplied_as_paths(self):
        for values in (
            dict(archive_ib=True),
            dict(archive_theta=True),
            dict(indexes=["SPX"]),
            dict(ib=True, indexes=["UNKNOWN"]),
            dict(news_text=True),
            dict(cache="/etc"),
            dict(ib=1),
            dict(theta="free"),
            dict(theta="pro", budget_gib=0),
            dict(cache="/mnt/store/../secret"),
            dict(cache="/srv/this-does-not-exist"),
            dict(macro_source="x", macro_license="test", macro_until="2020-01-01"),
        ):
            with self.subTest(values), self.assertRaises(Refused):
                self.policy(**values)
        self.assertFalse(self.cfg.production.exists())
        self.accounts()
        self.assertFalse(self.owner.collect_ib())
        self.assertFalse(self.app.gateway.processes)

    def test_independent_tiers_and_vx_contract_dates(self):
        for tier, start in policy.START.items():
            self.policy(theta=tier)
            cfg = policy.current(self.cfg)
            folder = policy.materialize(self.cfg, cfg)
            options = json.loads(read(folder / "options.json"))
            self.assertEqual(options["history_start"], start)
            self.assertEqual(options["minutes"], tier == "pro")
            self.assertEqual(options["trade_quotes"], tier != "value")
            self.assertEqual(options["daily_greeks"], tier != "value")
            self.assertEqual(options["ohlc"], "all")
            self.assertTrue(options["all_roots"] and options["all_details"])
            radar = policy.radar(cfg, False, True, {})
            self.assertNotIn("ib", radar)
            self.assertEqual(radar["theta"]["history_only"], tier != "pro")
            self.assertEqual(radar["theta"]["capture_trades"], tier == "pro")
            self.assertNotIn("archive_config", options)
        self.policy(ib=True, indexes=["SPX", "VIX"], vx=True)
        contracts = vx_expirations(
            date(2025, 2, 3), lambda day: day.weekday() < 5 and day != date(2025, 4, 18)
        )
        self.assertIn("VX-20250318", contracts)  # Good Friday
        self.assertIn("VX-20250219", contracts)
        radar = policy.radar(policy.current(self.cfg), True, False, contracts)
        self.assertNotIn("theta", radar)
        self.assertEqual(
            set(radar["ib"]["full_market"]["references"]), {"SPX", "VIX", *contracts}
        )
        self.assertEqual(radar["ib"]["full_market"]["max_in_flight"], 3)

    def test_backup_preserves_both_crypt_roots_and_recovery_key_without_ui_leak(self):
        self.accounts()
        result = self.remote()
        cfg = policy.current(self.cfg)
        private = policy.materialize(self.cfg, cfg)
        before = read(private / "history.json")
        storage = json.loads(before)
        macro = json.loads(read(private / "macro.json"))
        self.assertEqual(len(storage["series"]), 7)
        self.assertEqual(storage["max_bytes"] + macro["max_bytes"], 16 * policy.GIB)
        self.assertNotEqual(storage["cache"], macro["cache"])
        raw = read(private / "history.conf").decode()
        for key in ("primary", "backup", "key", "password"):
            if cfg[key]:
                self.assertNotIn(cfg[key], json.dumps(result))
        self.assertNotIn("example", json.dumps(result))
        self.assertIn("[history-backup]", raw)
        self.assertIn("[history]", raw)
        self.assertEqual(raw.count("type = drive"), 2)
        self.assertEqual(raw.count("type = crypt"), 0)
        self.assertNotIn("test-folder-only", raw)
        self.assertFalse(self.app.strategy.children)
        with self.assertRaisesRegex(Refused, "drive_folder"):
            self.owner.check_drive(DRIVE.replace(b"test-folder-only", b"history-only"))
        backup = seal("synthetic", self.cfg.export(), "this is a test only")
        self.assertNotIn(cfg["key"].encode(), backup)
        self.cfg.production.unlink()
        self.app.save(unseal("synthetic", backup, "this is a test only"))
        self.assertEqual(policy.current(self.cfg), cfg)
        policy.materialize(self.cfg, cfg)
        self.assertEqual(read(private / "history.json"), before)
        with self.assertRaisesRegex(Refused, "drive_folder"):
            self.policy(ib=True, archive_ib=True, primary="another-folder")
        with self.assertRaisesRegex(Refused, "drive_folder"):
            self.policy(ib=True, archive_ib=True, backup="history-only")

    def test_migrate_history_identities_without_old_credentials_or_local_paths(self):
        self.accounts()
        self.remote()
        original = policy.current(self.cfg)
        private = policy.materialize(self.cfg, original)
        old = json.loads(read(private / "history.json"))
        old["series"]["ib-bars"]["version"] = "legacy.3"
        old["series"]["ib-bars"]["hot_sessions"] = 31
        old["protected"] = ["SPY"]
        old["cache"] = "/opt/no-longer-mounted"
        remotes = (
            '[history-drive]\ntype = drive\nroot_folder_id = history-only\ntoken = {"access_token":"old-token","refresh_token":"old-token"}\n\n'
            "[history]\ntype = crypt\nremote = history-drive:\npassword = "
            + "a"
            * 45
            + "\n\n"
            '[history-backup-drive]\ntype = drive\nroot_folder_id = second-folder\ntoken = {"access_token":"old-token","refresh_token":"old-token"}\n\n'
            "[history-backup]\ntype = crypt\nremote = history-backup-drive:\npassword = "
            + "a"
            * 45
            + "\n"
            "password2 = " + "b" * 45 + "\n"
        )
        self.cfg.production.unlink()
        cfg = dict(
            policy.DEFAULT, ib=True, archive_ib=True, theta="pro", archive_theta=True
        )
        upload = {"history": json.dumps(old), "remotes": remotes}
        with patch(
            "production_restore.empty_folders",
            side_effect=AssertionError("not a new disk"),
        ):
            result = self.invoke("production", value=cfg, restore=upload)
        migrated = policy.current(self.cfg)
        self.assertNotIn(original["key"], json.dumps(result))
        policy.materialize(self.cfg, migrated)
        updated = json.loads(read(private / "history.json"))
        self.assertNotEqual(updated["cache"], old["cache"])
        self.assertEqual(updated["series"], old["series"])
        self.assertEqual(updated["catalog_key"], old["catalog_key"])
        self.assertEqual(updated["protected"], ["SPY"])
        combined = read(private / "history.conf")
        self.assertNotIn(b"old-token", combined)
        self.assertIn(b"password2 = " + b"b" * 45, combined)
        with self.assertRaises(Refused):
            self.invoke("production", value=cfg, restore=upload)
        before = read(self.cfg.production)
        with self.assertRaisesRegex(Refused, "drive_folder"):
            self.app.save({"production": dict(migrated, key="f" * 64)})
        self.assertEqual(before, read(self.cfg.production))

    def test_new_archive_must_have_two_empty_folders_and_conflicting_roots_fail_closed(
        self,
    ):
        write(self.app.drive.path, DRIVE)
        with (
            patch(
                "production_policy.subprocess.run", return_value=Mock(stdout=b"y" * 45)
            ),
            patch.object(
                Drive, "run", side_effect=[b"", b"opaque-old-root/\n"]
            ) as listing,
        ):
            with self.assertRaisesRegex(Refused, "archive_exists"):
                self.policy(
                    ib=True,
                    archive_ib=True,
                    primary="first-folder",
                    backup="second-folder",
                )
            self.assertFalse(self.cfg.production.exists())
            self.assertEqual(listing.call_count, 2)
        with patch.object(Drive, "run", side_effect=AssertionError("no Drive")):
            with self.assertRaisesRegex(Refused, "drive_folder"):
                self.policy(
                    ib=True,
                    archive_ib=True,
                    primary="same-folder",
                    backup="same-folder",
                )

    def test_same_folder_link_and_id_are_rejected_before_key_generation(self):
        write(self.app.drive.path, DRIVE)
        with (
            patch.object(
                policy.secrets, "token_hex", side_effect=AssertionError("no new key")
            ),
            patch(
                "production_policy.subprocess.run",
                side_effect=AssertionError("no rclone"),
            ),
            self.assertRaisesRegex(Refused, "drive_folder"),
        ):
            self.policy(
                ib=True,
                archive_ib=True,
                primary="https://drive.google.com/drive/folders/same-folder?usp=sharing",
                backup="same-folder",
            )
        self.assertFalse(self.cfg.production.exists())

    def test_ledger_licenses_preserved_and_cold_study_count_uses_its_own_receipts(self):
        with sqlite3.connect(self.owner.ledger / "options-v1.sqlite") as db:
            db.executescript("""
                CREATE TABLE option_owner(id INTEGER, license TEXT);
                CREATE TABLE work(day TEXT, state TEXT);
                CREATE TABLE source_days(released INTEGER);
                CREATE TABLE cold_study(day TEXT,root TEXT);
            """)
            db.execute(
                "INSERT INTO option_owner VALUES (?,?)", (1, "approved-existing")
            )
            db.execute("INSERT INTO work VALUES (?,?)", ("2000-01-03", "done"))
            db.execute("INSERT INTO source_days VALUES (?)", (1,))
            db.executemany(
                "INSERT INTO cold_study VALUES (?,?)",
                [("2000-01-03", code) for code in ("EXAMPLE", "TEST")],
            )
        self.assertEqual(self.owner.summary()["theta_license"], "approved-existing")
        with self.assertRaisesRegex(Refused, "license"):
            self.policy(theta="standard")
        self.policy(theta="standard", theta_license="approved-existing")
        data, errors = observe(self.owner.ledger, self.root / "cache", 32)
        self.assertEqual(errors, set())
        self.assertEqual(data["coverage"][0]["archived"], 2)

    def test_databento_controller_uses_the_same_status_for_both_pages(self):
        self.update(**self.setup_exchange())
        with sqlite3.connect(self.owner.ledger / "databento-v1.sqlite") as db:
            db.executescript("""
                CREATE TABLE definitions(symbol,since,until_day,available);
                CREATE TABLE received(feed,day,symbol,actual,expected,archive);
            """)
            db.execute(
                "INSERT INTO definitions VALUES (?,?,?,?)",
                ("SYN", "2024-01-01", "9999-12-31", 1),
            )
        child = Mock()
        child.poll.return_value = None
        with (
            patch("production_service.subprocess.Popen", return_value=child),
            patch("production_service.signal_group"),
            patch("production_service.listening", return_value=False),
            patch("production_service.market.schedule", return_value="running"),
            patch.object(self.owner.backfill, "sample"),
        ):
            try:
                self.owner.tick()
                primary = json.loads(read(self.owner.run / "status.json"))
                host = self.owner.summary()
                self.assertIn(
                    {
                        "component": "databento",
                        "state": host["source_states"]["databento"],
                    },
                    primary["services"],
                )
                self.assertTrue(primary["symbols_known"])
                self.assertEqual(primary["symbols"], 1)
                detail = host["databento_status"]
                self.assertEqual(detail["symbols"], 1)
                self.assertIn(detail["coverage"], primary["coverage"])
                self.assertEqual(detail["coverage"]["completed"], 0)
            finally:
                self.owner.close()

    def test_databento_only_roster_coverage_and_unknown(self):
        import production_market as market

        cfg = dict(
            databento=True,
            databento_license="synthetic",
            eq_start="2025-01-01",
            eq_daily=False,
            eq_summary=False,
            eq_mini=True,
        )
        ledger = self.owner.ledger

        def snapshot():
            return observe(ledger, self.root / "cache", 16, cfg=cfg)

        empty, errors = snapshot()
        self.assertFalse(errors)
        self.assertFalse(empty["symbols_known"])
        path = ledger / "databento-v1.sqlite"
        feed = market.feed_id(cfg, "mini")
        with sqlite3.connect(path) as db:
            db.executescript("""
                CREATE TABLE definitions(symbol,since,until_day,available);
                CREATE TABLE received(feed,day,symbol,actual,expected,archive);
                CREATE TABLE archive_review(feed,day,symbol);
            """)
            db.executemany(
                "INSERT INTO definitions VALUES (?,?,?,?)",
                [
                    ("OLD", "2021-01-01", "9999-12-31", 1),
                    ("OLD", "2021-01-01", "2022-01-01", 2),
                    ("FUTURE", "2021-01-01", "9999-12-31", 9_000_000_000_000_000_000),
                ],
            )
        known, errors = snapshot()
        self.assertFalse(errors)
        self.assertTrue(known["symbols_known"])
        self.assertEqual(known["symbols"], 0)
        with sqlite3.connect(path) as db:
            db.execute(
                "INSERT INTO definitions VALUES (?,?,?,?)",
                ("PRIVATE", "2025-01-01", "9999-12-31", 1),
            )
            db.executemany(
                "INSERT INTO received VALUES (?,?, 'PRIVATE',?,?,?)",
                [
                    (feed, "2025-01-02", 390, 390, "private-marker"),
                    (feed, "2025-01-03", 173, 390, None),
                    (feed, "2025-01-06", 390, 390, None),
                    ("retired", "2025-01-07", 390, 390, "retired"),
                ],
            )
            db.execute(
                "INSERT INTO archive_review VALUES (?,'2025-01-06','PRIVATE')", (feed,)
            )
        status, errors = snapshot()
        self.assertFalse(errors)
        self.assertEqual(status["symbols"], 1)
        self.assertNotIn("private", json.dumps(status).lower())
        self.assertEqual(
            status["coverage"],
            [
                dict(
                    product="databento",
                    first_day="2025-01-02",
                    last_day="2025-01-06",
                    completed=1,
                    pending=1,
                    gaps=1,
                    blocked=1,
                    archived=1,
                )
            ],
        )
        self.owner.detail = status
        self.owner.source_states = {"databento": "running"}
        with patch.object(policy, "summary", return_value={**policy.DEFAULT, **cfg}):
            host = self.owner.summary()
            self.assertEqual(
                host["databento_status"],
                dict(symbols=1, coverage=status["coverage"][0]),
            )
            self.assertEqual(host["source_states"]["databento"], "running")
        with sqlite3.connect(path) as db:
            db.execute("DROP TABLE received")
        invalid, errors = snapshot()
        self.assertEqual(errors, {"databento"})
        self.assertFalse(invalid["symbols_known"])
        self.assertEqual(invalid["coverage"], [])

    def test_gaps_storage_and_symbols_do_not_include_an_account_or_raw_records(self):
        with sqlite3.connect(self.owner.ledger / "minutes-v1.sqlite") as db:
            db.executescript("""
                CREATE TABLE listings(until_day);
                CREATE TABLE jobs(day,state,source,actual,archive);
            """)
            db.executemany(
                "INSERT INTO listings VALUES (?)", [(None,), (None,), ("2024-12-31",)]
            )
            db.executemany(
                "INSERT INTO jobs VALUES (?,?,?,?,?)",
                [
                    ("2025-01-02", "complete", "ibkr", 390, "private-digest"),
                    ("2025-01-03", "retry", "ibkr", 20, None),
                    ("2025-01-06", "blocked", "ibkr", 0, None),
                    ("2025-01-07", "complete", "databento", 390, None),
                ],
            )
        cache = policy.cache_directory(self.cfg, policy.current(self.cfg))
        detail, errors = observe(self.owner.ledger, cache, 32)
        self.assertFalse(errors)
        self.assertEqual(detail["symbols"], 2)
        self.assertEqual(
            detail["coverage"],
            [
                dict(
                    product="ibkr",
                    first_day="2025-01-02",
                    last_day="2025-01-03",
                    completed=1,
                    pending=1,
                    gaps=1,
                    blocked=1,
                    archived=1,
                )
            ],
        )
        self.assertEqual(detail["storage"]["budget_mib"], 32768)
        self.assertNotIn("private-digest", json.dumps(detail))
        (self.owner.ledger / "options-v1.sqlite").symlink_to(
            self.cfg.directory / "web.env"
        )
        self.assertIn("options", observe(self.owner.ledger, cache, 32)[1])

    def test_unified_manual_sampler_uses_the_standalone_writer_directory(self):
        self.app.strategy.data = self.root / "isolated-market"
        self.app.strategy.settings["FERTILE_ENABLE_MARKET_RADAR"] = "1"
        ledger = self.app.strategy.data / "market-radar"
        self.owner.unified = True
        with (
            patch.object(
                health, "option_pressure", return_value=(True, False)
            ) as pressure,
            patch.object(self.owner.backfill, "sample") as sample,
        ):
            self.owner.manual_sample()
            pressure.assert_called_once_with(ledger)
            sample.assert_called_once_with(
                ledger,
                self.root / "cache",
                ibkr=True,
                theta=True,
                databento=True,
                realtime=True,
            )

    def test_full_roster_survives_encrypted_backup_and_restore(self):
        from host_drive import LIMIT, snapshot_payload

        self.remote()
        roster = "\n".join(
            f"ABCD{i:04d},XNYS,stock,2025-01-01,,1735690000000000000,d1"
            for i in range(580)
        )
        self.update(eq_definitions=roster)
        drive = self.app.drive
        objects = {}

        def transport(operation, target, *args, body=b""):
            if operation == "rcat":
                objects[target] = body
            return objects[target]

        password = "synthetic passphrase"
        with patch.object(drive, "run", side_effect=transport):
            name = drive.backup(password)
            self.assertGreater(len(objects["setup:" + name]), 32768)
            with patch.object(drive, "listing", return_value=[name]):
                payload, _ = drive.preview(name, password)
            self.assertEqual(payload["production"]["eq_definitions"], roster)
        with self.assertRaisesRegex(Refused, "snapshot_size"):
            snapshot_payload({"large": "界" * (LIMIT // 3)})

    def test_legacy_manual_options_use_v1_without_starting_collectors(self):
        strategy = self.app.strategy
        strategy.release = self.root / "legacy-release"
        strategy.settings.update(
            FERTILE_ENABLE_MARKET_RADAR="1", FERTILE_ENABLE_OPTION_HISTORY="1"
        )
        replay = service.Production(self.app)
        with patch.object(replay.thread, "start") as start:
            replay.start()
            start.assert_not_called()

        strategy.settings["FERTILE_MARKET_SOURCE"] = "ib"
        strategy.data = self.root / "private-data"
        ledger = strategy.data / "market-radar"
        ledger.mkdir(parents=True)
        owner = service.Production(self.app)
        self.addCleanup(owner.close)
        path = owner.backfill.path
        with (
            patch.object(owner.thread, "start") as start,
            patch.object(owner, "job") as job,
            patch.object(health, "option_pressure") as pressure,
            patch.object(health, "cpu_ticks", side_effect=[(n,) * 8 for n in range(7)]),
            patch.object(health, "measure", return_value={"cpu_bps": 500}) as measure,
        ):
            owner.start()
            start.assert_called_once()
            pressure.return_value = (False, False)
            owner.manual_sample()
            self.assertFalse(path.exists())
            for current, backlog, failure, ready in (
                (True, False, "", True),
                (True, True, "", False),
                (True, False, "", True),
                (True, False, "expired", False),
                (True, False, "", True),
                (False, False, "", False),
            ):
                with self.subTest(current=current, backlog=backlog, failure=failure):
                    pressure.return_value = (current, backlog)
                    strategy.failure = failure
                    owner.manual_sample()
                    pressure.assert_called_with(ledger)
                    self.assertEqual(
                        measure.call_args.args[:2], (ledger, self.root / "cache")
                    )
                    signal = json.loads(read(path))
                    self.assertEqual(signal["schema"], "production-backfill.v1")
                    self.assertFalse(signal["ibkr_ready"])
                    self.assertIs(signal["theta_ready"], ready)
                    self.assertNotIn("databento_ready", signal)
            with patch.object(
                owner.shutdown, "wait", side_effect=lambda _: owner.request_shutdown()
            ) as wait:
                owner.loop()
                wait.assert_called_once_with(health.INTERVAL)
            self.assertFalse(path.exists())
            job.assert_not_called()

    def test_manual_writers_keep_the_original_market_owner(self):
        self.app.strategy.release = self.root / "legacy-release"
        self.accounts()
        self.policy(ib=True, theta="standard")
        for flag in ("FERTILE_ENABLE_MARKET_RADAR", "FERTILE_ENABLE_OPTION_HISTORY"):
            with (
                self.subTest(flag=flag),
                patch.dict(self.app.strategy.settings, {flag: "1"}),
            ):
                manual = service.Production(self.app)
                self.assertEqual(manual.summary(), {"manual": True})
                with (
                    patch.object(manual.thread, "start") as start,
                    patch.object(self.app.gateway, "login") as login,
                ):
                    manual.start()
                    manual.monitor()
                    start.assert_not_called()
                    login.assert_not_called()
                with self.assertRaisesRegex(Refused, "manual_collection"):
                    manual.check_settings(policy.current(self.cfg))

    def test_job_order_drive_retry_and_theta_independence(self):
        self.accounts()
        self.remote()
        owner = self.owner

        def spawn(argv, **kwargs):
            child = Mock(args=list(map(str, argv)))
            child.poll.return_value = None
            return child

        with (
            patch("production_service.subprocess.Popen", side_effect=spawn),
            patch("production_service.signal_group"),
            patch("production_service.listening", return_value=False) as listening,
        ):
            owner.tick()
            jobs = owner.jobs
            self.assertNotIn("radar", jobs)
            self.assertNotIn("universe", jobs)
            self.assertNotIn("options", jobs)
            for key in ("ib", "theta"):
                self.assertIn("--recover-legacy", jobs["resume-" + key].process.args)
                self.assertNotIn("checkpoint-" + key, jobs)
            for key in ("install-terminal", "resume-theta"):
                jobs[key].process.poll.return_value = 0
            jobs["resume-ib"].process.poll.return_value = 1
            jobs["install-gateway"].process.poll.return_value = 1
            owner.tick()
            self.assertNotIn("universe", jobs)
            self.assertIn("terminal", jobs)
            self.assertIn("checkpoint-theta", jobs)
            self.assertIn("macro", jobs)
            listening.return_value = True
            owner.tick()
            self.assertIn("options", jobs)
            self.assertIn("--follow", jobs["options"].process.args)
            options = jobs["options"].process
            self.assertNotIn("ib", json.loads(read(owner.private / "radar.json")))
            # IB recovery may briefly need the shared radar directory lock,
            # but never owns or restarts the independent Theta history loop.
            jobs["resume-ib"].next = 0
            owner.tick()
            jobs["resume-ib"].process.poll.return_value = 0
            owner.tick()
            self.assertIn("automatic", jobs["universe"].process.args)
            self.assertIn("--approved", jobs["universe"].process.args)
            self.assertNotIn("--input", jobs["universe"].process.args)
            self.assertIn("checkpoint-ib", jobs)
            self.assertNotIn("archive-ib", jobs)
            (owner.ledger / "minutes-v1.sqlite").touch(mode=0o600)
            jobs["universe"].process.poll.return_value = 0
            owner.tick()
            self.assertIn("archive-ib", jobs)
            self.assertIn("--release", jobs["archive-ib"].process.args)
            self.assertIn("ib", json.loads(read(owner.private / "radar.json")))
            jobs["archive-ib"].process.poll.return_value = 1
            owner.tick()
            self.assertTrue(jobs["archive-ib"].failed)
            self.assertIs(options, jobs["options"].process)
            jobs["archive-ib"].next = 0
            owner.tick()
            self.assertIn("archive", jobs["archive-ib"].process.args)
            self.assertIs(options, jobs["options"].process)
            self.assertFalse(self.app.strategy.children)
            self.assertFalse(self.app.gateway.processes)
            owner.stop(*jobs)

    def test_explicit_gateway_stop_survives_unrelated_settings_and_restart(self):
        self.accounts()
        self.policy(ib=True)
        self.invoke("stop-gateway")
        self.assertTrue(self.owner.paused.exists())
        self.policy(ib=True, theta="value", budget_gib=12)
        restarted = service.Production(self.app)
        restarted.gateway_installed = True
        with patch.object(self.app.gateway, "login") as login:
            restarted.monitor()
            login.assert_not_called()
            self.assertEqual(restarted.gateway_status, "disabled")
            self.invoke("login-gateway", mode="paper")
            login.assert_called_once_with("paper", False, collection=True)
        self.assertFalse(self.owner.paused.exists())
        self.assertFalse(self.app.strategy.local_feed.exists())
        self.assertFalse(self.app.strategy.auto.exists())

    def test_start_errors_back_off_and_only_log_safe_fields(self):
        job = service.Job("archive-ib")
        logs = StringIO()
        with (
            redirect_stdout(logs),
            patch.object(service.time, "monotonic", return_value=0) as clock,
            patch.object(
                service.subprocess, "Popen", side_effect=OSError("private path")
            ) as spawn,
        ):
            for now, delay in (
                (0, 60),
                (60, 120),
                (180, 240),
                (420, 480),
                (900, 900),
                (1800, 900),
            ):
                clock.return_value = now
                self.assertEqual(
                    job.tick({}, self.root, ["private argument"]), "retrying"
                )
                self.assertEqual(job.next, now + delay)
                clock.return_value = job.next - 1
                self.assertEqual(
                    job.tick({}, self.root, ["private argument"]), "retrying"
                )
        self.assertEqual(spawn.call_count, 6)
        self.assertIn(
            "production archive-ib start_failed retry_in=900s", logs.getvalue()
        )
        self.assertNotIn("private", logs.getvalue())

    def test_opt_in_source_directory_is_local_and_never_inherited(self):
        key = "FINANCE_SOURCE_OBSERVATIONS"
        self.assertNotIn(key, self.owner.env)
        journal = private_dir(self.root / "data/private-diagnostics")
        source = private_dir(journal / "sources")
        with patch.dict(self.app.strategy.env, {key: "inherited"}):
            self.assertEqual(service.Production(self.app).env[key], str(source))
            source.chmod(0o755)
            self.assertNotIn(key, service.Production(self.app).env)
            source.rename(journal / "unsafe")
            source.symlink_to(journal / "unsafe", target_is_directory=True)
            self.assertNotIn(key, service.Production(self.app).env)

    def test_failing_job_retries_without_busy_loop_or_duplicate_workers(self):
        now = 1
        child = Mock()
        child.poll.return_value = 1
        job = service.Job("history")
        with (
            patch.object(service.time, "monotonic", side_effect=lambda: now),
            patch.object(service.subprocess, "Popen", return_value=child) as spawn,
        ):
            self.assertEqual(
                job.tick({}, self.root, ["synthetic"], interval=0), "starting"
            )
            self.assertEqual(
                job.tick({}, self.root, ["synthetic"], interval=0), "retrying"
            )
            self.assertEqual(
                job.tick({}, self.root, ["synthetic"], interval=0), "retrying"
            )
            self.assertEqual(spawn.call_count, 1)
            now += service.RETRY
            self.assertEqual(
                job.tick({}, self.root, ["synthetic"], interval=0), "starting"
            )
            child.poll.return_value = 0
            self.assertEqual(
                job.tick({}, self.root, ["synthetic"], interval=0), "running"
            )
            self.assertTrue(job.success)
            now += 9999
            self.assertEqual(
                job.tick({}, self.root, ["synthetic"], interval=0), "running"
            )
            self.assertEqual(spawn.call_count, 2)


class _VirtualSetupDrive:
    """Shared virtual Drive hierarchy serving both Intent (lsjson/cat) and macro (lsf/copyto)."""

    def __init__(self, tree: dict[str, dict], bound_subpath: str = ""):
        self.tree = tree
        self.bound_subpath = bound_subpath.strip("/")
        self.denied: dict[str, tuple[int, bytes]] = {}
        self.rclone_calls: list[list[str]] = []

    def _resolve_node(self, rel: str):
        parts = [p for p in (self.bound_subpath + "/" + rel).split("/") if p]
        node: object = self.tree
        for part in parts:
            if not isinstance(node, dict) or "children" not in node:
                return None
            node = node["children"].get(part)
            if node is None:
                return None
        return node

    def _full_rel(self, rel: str) -> str:
        return "/".join(p for p in (self.bound_subpath + "/" + rel).split("/") if p)

    def drive_run(self, cmd: str, target: str, *args):
        assert ".." not in target and all(".." not in str(a) for a in args)
        assert target.startswith("setup:")
        rel = target[6:].strip("/")
        node = self._resolve_node(rel)
        if cmd == "lsjson":
            if node is None or "children" not in node:
                raise Refused("drive")
            rows = []
            for name, item in sorted(node["children"].items()):
                if "children" in item:
                    rows.append(
                        dict(
                            ID=item["id"],
                            Path=name,
                            Name=name,
                            MimeType="inode/directory",
                            ModTime="2026-01-01T00:00:00Z",
                            IsDir=True,
                            Size=-1,
                        )
                    )
                else:
                    body = item["bytes"]
                    rows.append(
                        dict(
                            ID=item["id"],
                            Path=name,
                            Name=name,
                            MimeType=item.get("mime", "text/csv; charset=utf-8"),
                            ModTime="2026-01-01T00:00:00Z",
                            IsDir=False,
                            Size=len(body),
                            Hashes=dict(md5=hashlib.md5(body, usedforsecurity=False).hexdigest()),
                        )
                    )
            return json.dumps(rows).encode()
        if cmd == "cat":
            if node is None or "bytes" not in node:
                raise Refused("drive")
            return node["bytes"]
        raise AssertionError(f"unexpected Drive command: {cmd}")

    def subprocess_run(self, argv, **_):
        args = [str(a) for a in argv]
        assert all(".." not in a for a in args)
        self.rclone_calls.append(args)
        if "lsf" in args:
            target = args[args.index("lsf") + 1]
            assert target.startswith("setup:")
            rel = target[6:].strip("/")
            full = self._full_rel(rel)
            if full in self.denied:
                code, stderr = self.denied[full]
                raise subprocess.CalledProcessError(code, args, stderr=stderr)
            node = self._resolve_node(rel)
            if node is None or "children" not in node:
                raise subprocess.CalledProcessError(3, args, stderr=b"directory not found")
            files_only = "--files-only" in args
            dirs_only = "--dirs-only" in args
            include_zip = "/*.zip" in args
            lines = []
            for name, item in sorted(node["children"].items()):
                is_dir = "children" in item
                if files_only and is_dir:
                    continue
                if dirs_only and not is_dir:
                    continue
                if include_zip and (is_dir or not name.endswith(".zip")):
                    continue
                lines.append(name + ("/" if is_dir else ""))
            out = ("\n".join(lines) + ("\n" if lines else "")).encode()
            return Mock(stdout=out, stderr=b"")
        if "copyto" in args:
            idx = args.index("copyto")
            target, dest = args[idx + 1], Path(args[idx + 2])
            assert target.startswith("setup:")
            rel = target[6:].strip("/")
            full = self._full_rel(rel)
            if full in self.denied:
                code, stderr = self.denied[full]
                raise subprocess.CalledProcessError(code, args, stderr=stderr)
            node = self._resolve_node(rel)
            if node is None or "bytes" not in node:
                raise subprocess.CalledProcessError(3, args, stderr=b"object not found")
            dest.write_bytes(node["bytes"])
            return Mock(stdout=b"", stderr=b"")
        raise AssertionError(f"unexpected rclone argv: {args}")


class SharedSetupRootIntegration(unittest.TestCase):
    def setUp(self):
        self.release = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        fin_pkg = self.release / "finance/python/fertile_finance"
        for sub in ("core", "runtime"):
            (fin_pkg / sub).mkdir(parents=True)
        (fin_pkg / "core/market_policy.json").write_text(
            json.dumps(
                dict(
                    version="market-policy.v1",
                    futures={"ES": {"depth": 4}},
                    indexes={"SPX": "CBOE"},
                    aliases={"SPXW": "SPX"},
                    legacy_indexes={},
                    focus_series={"SPX": ["SPXW"]},
                )
            )
        )
        (fin_pkg / "runtime/reference_owner.py").touch()
        real_seed_mod = REPO / "finance/python/fertile_finance/data_layer/macro_seed.py"
        if real_seed_mod.is_file():
            if str(REPO / "finance/python") not in sys.path:
                sys.path.insert(0, str(REPO / "finance/python"))
            from fertile_finance.data_layer.macro_seed import audit_seed

            self.audit_seed = audit_seed
        else:
            from zipfile import ZipFile

            def fallback_audit(seed_path: Path, *, source: str, archive_sha256=None):
                with seed_path.open("rb") as f:
                    self.assertEqual(hashlib.file_digest(f, "sha256").hexdigest(), archive_sha256)
                with ZipFile(seed_path) as zf:
                    manifest = json.loads(zf.read("manifest.json"))
                self.assertEqual(manifest["schema"], "macro-seed.v1")
                self.assertEqual(set(manifest["streams"]), {source})
                return {"status": "checked"}

            self.audit_seed = fallback_audit
        self.fed_sha, self.fed_zip = _make_seed_zip("fed", edition="2026-01-10")
        self.nasdaq_sha, self.nasdaq_zip = _make_seed_zip("nasdaq", edition="2026-01-11")
        self.tree = {
            "id": "folder-fertile-root",
            "children": {
                "config": {
                    "id": "folder-config-sub",
                    "children": {
                        "futures-roots.csv": {
                            "id": "file-futures-csv",
                            "bytes": b"root\nES\n",
                        },
                        "index-roots.csv": {
                            "id": "file-indexes-csv",
                            "bytes": b"root\nSPX\n",
                        },
                        "option-focus-underlyings.csv": {
                            "id": "file-focus-csv",
                            "bytes": b"root\nSPX\n",
                        },
                    },
                },
                "data": {
                    "id": "folder-data-sub",
                    "children": {
                        "macro": {
                            "id": "folder-data-macro",
                            "children": {
                                "fed": {
                                    "id": "folder-macro-fed",
                                    "children": {
                                        f"{self.fed_sha}.zip": {
                                            "id": "file-fed-seed",
                                            "mime": "application/zip",
                                            "bytes": self.fed_zip,
                                        }
                                    },
                                }
                            },
                        },
                        "fundamentals": {
                            "id": "folder-data-fundamentals",
                            "children": {
                                "nasdaq": {
                                    "id": "folder-fund-nasdaq",
                                    "children": {
                                        f"{self.nasdaq_sha}.zip": {
                                            "id": "file-nasdaq-seed",
                                            "mime": "application/zip",
                                            "bytes": self.nasdaq_zip,
                                        }
                                    },
                                }
                            },
                        },
                    },
                },
            },
        }

    def _provision_host(self, folder_stub: str) -> tuple[Path, object, bytes]:
        from host_config import Config
        import production_intent as intent_mod

        host = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for sub in ("run", "data"):
            private_dir(host / sub)
        cfg = Config(host)
        conf_bytes = (
            f"[setup]\ntype = drive\nroot_folder_id = {folder_stub}\n".encode()
            + b'token = {"access_token":"example","refresh_token":"fake-token"}\n'
        )
        write(cfg.directory / "setup-rclone.conf", conf_bytes)
        return host, cfg, conf_bytes

    def _mock_single_archive(self, host: Path, source_name: str):
        repo_dir = private_dir(host / f"archive-{source_name}")
        archive = Mock()
        archive.settings = {"series": {"events": {"source": source_name, "license": "licensed"}}}
        archive.source.return_value = source_name
        archive.resume.return_value = {"status": "ready"}
        repo = Mock()
        repo.root = repo_dir
        repo.active.return_value = None
        archive._open.return_value = repo

        def checked_import(alias, seed_path, *, archive_sha256=None):
            self.assertEqual(alias, "events")
            audited = self.audit_seed(seed_path, source=source_name, archive_sha256=archive_sha256)
            self.assertEqual(audited["status"], "checked")
            return {"status": "staged", "rows": 1, "changed": True}

        archive.import_seed.side_effect = checked_import
        archive.publish.return_value = {"status": "published"}
        return archive

    def test_reproduction_matrix_across_shared_and_legacy_single_roots(self):
        import production_intent as intent_mod

        cases = (
            (
                "fertile/config",
                "config",
                "folder-config-sub",
                "intent_preview",
                "setup_root_config_only",
                0,
                0,
                "setup_root_config_only",
                "setup_root_config_only",
            ),
            (
                "fertile/data",
                "data",
                "folder-data-sub",
                "setup_root_data_only",
                "setup_root_data_only",
                1,
                1,
                "imported",
                "setup_root_data_only",
            ),
            (
                "fertile",
                "",
                "folder-fertile-root",
                "intent_preview",
                None,
                1,
                1,
                "imported",
                None,
            ),
        )
        for (
            label,
            subpath,
            folder_stub,
            expected_intent,
            expected_intent_notice,
            expected_fed,
            expected_nasdaq,
            expected_macro_state,
            expected_macro_notice,
        ) in cases:
            with self.subTest(setup_root=label):
                host, cfg, conf_bytes = self._provision_host(folder_stub)
                vdrive = _VirtualSetupDrive(self.tree, bound_subpath=subpath)
                drive_obj = Drive(cfg)
                with patch.object(drive_obj, "run", side_effect=vdrive.drive_run):
                    intent = intent_mod.Intent(cfg, self.release, drive_obj)
                    self.assertEqual(intent.synchronize(), expected_intent)
                    st = intent.status()
                    self.assertEqual(st.get("root_notice"), expected_intent_notice)
                    if expected_intent == "intent_preview":
                        self.assertEqual(st["diff"]["futures"]["add"], ["ES"])
                        self.assertEqual(st["diff"]["indexes"]["add"], ["SPX"])

                counts = {}
                for src in ("fed", "nasdaq"):
                    archive = self._mock_single_archive(host, src)
                    mod = Mock(MacroArchive=Mock(return_value=archive))
                    with (
                        patch.object(jobs, "import_module", return_value=mod),
                        patch.object(jobs.subprocess, "run", side_effect=vdrive.subprocess_run),
                    ):
                        jobs.macro(host)
                    counts[src] = archive.import_seed.call_count
                    report = json.loads(read(host / "run/production/macro-import-status.json"))
                    self.assertEqual(report["state"], expected_macro_state)
                    self.assertEqual(report["root_notice"], expected_macro_notice)
                    if expected_macro_state == "setup_root_config_only":
                        self.assertNotEqual(report["state"], "no_new_packages")

                self.assertEqual(counts["fed"], expected_fed)
                self.assertEqual(counts["nasdaq"], expected_nasdaq)
                # Never alter root_folder_id or widen rclone scope.
                self.assertEqual((cfg.directory / "setup-rclone.conf").read_bytes(), conf_bytes)

    def test_three_remote_states_and_permission_denied_never_falls_back(self):
        host, _cfg, _conf = self._provision_host("folder-fertile-root")
        vdrive = _VirtualSetupDrive(self.tree, bound_subpath="")

        # 1) Directory missing for macro source and fundamentals source (both primary & fallback missing).
        del self.tree["children"]["data"]["children"]["macro"]["children"]["fed"]
        del self.tree["children"]["data"]["children"]["fundamentals"]["children"]["nasdaq"]
        for src in ("fed", "nasdaq"):
            archive = self._mock_single_archive(host, src)
            with (
                patch.object(
                    jobs,
                    "import_module",
                    return_value=Mock(MacroArchive=Mock(return_value=archive)),
                ),
                patch.object(jobs.subprocess, "run", side_effect=vdrive.subprocess_run),
            ):
                jobs.macro(host)
            report = json.loads(read(host / "run/production/macro-import-status.json"))
            self.assertEqual(report["state"], "directory_missing")
            self.assertEqual(report["sources"][src]["status"], "directory_missing")
            archive.import_seed.assert_not_called()

        # 2) Legacy fundamentals fallback succeeds ONLY when primary directory is missing (exit 3).
        self.tree["children"]["data"]["children"]["macro"]["children"]["nasdaq"] = {
            "id": "folder-legacy-nasdaq",
            "children": {
                f"{self.nasdaq_sha}.zip": {
                    "id": "file-legacy-nasdaq-seed",
                    "mime": "application/zip",
                    "bytes": self.nasdaq_zip,
                }
            },
        }
        archive = self._mock_single_archive(host, "nasdaq")
        with (
            patch.object(
                jobs,
                "import_module",
                return_value=Mock(MacroArchive=Mock(return_value=archive)),
            ),
            patch.object(jobs.subprocess, "run", side_effect=vdrive.subprocess_run),
        ):
            jobs.macro(host)
        self.assertEqual(archive.import_seed.call_count, 1)
        report = json.loads(read(host / "run/production/macro-import-status.json"))
        self.assertEqual(report["state"], "imported")
        self.assertTrue(report["sources"]["nasdaq"]["legacy_fallback"])

        # 3) Directory exists with no new packages: first via deduplication, then via empty directory.
        with (
            patch.object(
                jobs,
                "import_module",
                return_value=Mock(MacroArchive=Mock(return_value=archive)),
            ),
            patch.object(jobs.subprocess, "run", side_effect=vdrive.subprocess_run),
        ):
            jobs.macro(host)
        self.assertEqual(archive.import_seed.call_count, 1)
        report = json.loads(read(host / "run/production/macro-import-status.json"))
        self.assertEqual(report["state"], "no_new_packages")
        self.assertEqual(report["sources"]["nasdaq"]["deduplicated"], 1)
        self.assertEqual(report["sources"]["nasdaq"]["last_imported_sha256"], self.nasdaq_sha)

        self.tree["children"]["data"]["children"]["fundamentals"]["children"]["nasdaq"] = {
            "id": "folder-empty-nasdaq",
            "children": {},
        }
        vdrive.rclone_calls.clear()
        with (
            patch.object(
                jobs,
                "import_module",
                return_value=Mock(MacroArchive=Mock(return_value=archive)),
            ),
            patch.object(jobs.subprocess, "run", side_effect=vdrive.subprocess_run),
        ):
            jobs.macro(host)
        report = json.loads(read(host / "run/production/macro-import-status.json"))
        self.assertEqual(report["state"], "no_new_packages")
        self.assertFalse(report["sources"]["nasdaq"]["legacy_fallback"])
        self.assertFalse(any("setup:data/macro/nasdaq" in c for c in vdrive.rclone_calls))

        # 4) Permission denied on primary fundamentals directory NEVER falls back to legacy macro/nasdaq.
        for code, stderr in (
            (7, b""),
            (1, b"googleapi: Error 403: Insufficient Permission"),
            (3, b"oauth2: token expired or access denied"),
        ):
            with self.subTest(code=code, stderr=stderr):
                vdrive.denied["data/fundamentals/nasdaq"] = (code, stderr)
                vdrive.rclone_calls.clear()
                fresh_archive = self._mock_single_archive(host, "nasdaq")
                with (
                    patch.object(
                        jobs,
                        "import_module",
                        return_value=Mock(MacroArchive=Mock(return_value=fresh_archive)),
                    ),
                    patch.object(jobs.subprocess, "run", side_effect=vdrive.subprocess_run),
                    self.assertRaises(subprocess.CalledProcessError),
                ):
                    jobs.macro(host)
                fresh_archive.import_seed.assert_not_called()
                self.assertFalse(any("setup:data/macro/nasdaq" in c for c in vdrive.rclone_calls))
                report = json.loads(read(host / "run/production/macro-import-status.json"))
                self.assertEqual(report["state"], "permission_denied")
                self.assertEqual(report["sources"]["nasdaq"]["status"], "permission_denied")

    def test_auto_multi_source_discovery_progress_new_source_and_anomaly_isolation(
        self,
    ):
        from contextlib import closing
        import production_intent as intent_mod

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in (
            "run",
            "config",
            "cache",
            "data/replay",
            "data/research/research-v2",
        ):
            (root / name).mkdir(parents=True)
        (root / "run/control.lock").touch(mode=0o600)
        (root / "config/runtime.env").write_text(
            "FERTILE_MARKET_SOURCE=replay\nFERTILE_ENABLE_STRATEGY_SYNC=0\n"
        )
        secrets = private_dir(root / "secrets")
        initialize(secrets, "production", StringIO())
        key = admin_token(secrets)
        app = Console(root, REPO)
        self.addCleanup(app.production.close)
        session = app.authenticate("login", key)
        write(
            app.drive.path,
            DRIVE.replace(b"test-folder-only", b"folder-fertile-root"),
        )
        with (
            patch("production_policy.subprocess.run", return_value=Mock(stdout=b"a" * 45)),
            patch.object(Drive, "run", return_value=b""),
        ):
            app.dispatch(
                "production",
                dict(
                    value=dict(
                        policy.DEFAULT,
                        primary="folder-history-main",
                        backup="folder-history-copy",
                        macro_source="auto",
                        macro_license="licensed",
                        macro_until="2099-12-31",
                    )
                ),
                app.config.revision(),
                session,
            )
        cfg = policy.current(app.config)
        private = policy.materialize(app.config, cfg)
        compiled_macro = json.loads(read(private / "macro.json"))
        self.assertEqual(set(compiled_macro["series"]), policy.SUPPORTED_DRIVE_SOURCES)

        vdrive = _VirtualSetupDrive(self.tree, bound_subpath="")
        drive_obj = Drive(app.config)
        with patch.object(drive_obj, "run", side_effect=vdrive.drive_run):
            intent = intent_mod.Intent(app.config, self.release, drive_obj)
            self.assertEqual(intent.synchronize(), "intent_preview")

        # Stateful multi-source MacroArchive test double backed by real audit_seed & SQLite indices.
        repos: dict[str, Mock] = {}
        imported_calls: list[tuple[str, str]] = []

        def open_repo(alias: str):
            if alias not in repos:
                rdir = private_dir(private_dir(root / "cache/macro-repos") / alias)
                idx = rdir / "index.sqlite"
                repo = Mock()
                repo.root = rdir
                repo.active.return_value = None
                repo.index.return_value = idx
                repos[alias] = repo
            return repos[alias]

        archive = Mock()
        archive.settings = compiled_macro
        archive.cache = Path(compiled_macro["cache"])
        archive.resume.side_effect = lambda alias: {"status": "ready"}
        archive._open.side_effect = open_repo
        archive.publish.return_value = {"status": "published"}

        def import_seed(alias: str, seed_path: Path, *, archive_sha256: str | None = None):
            audited = self.audit_seed(seed_path, source=alias, archive_sha256=archive_sha256)
            self.assertEqual(audited["status"], "checked")
            repo = open_repo(alias)
            with closing(sqlite3.connect(repo.index.return_value)) as db, db:
                db.executescript(
                    "CREATE TABLE IF NOT EXISTS events(available INTEGER,recorded INTEGER);"
                    "CREATE TABLE IF NOT EXISTS quarantine_receipts(digest TEXT);"
                )
                db.execute(
                    "INSERT INTO events VALUES(?,?)",
                    (1767225600000000000, 1767225700000000000),
                )
            repo.active.return_value = {"checkpoint": archive_sha256}
            imported_calls.append((alias, str(archive_sha256)))
            return {"status": "staged", "rows": 1, "changed": True}

        archive.import_seed.side_effect = import_seed
        mod = Mock(MacroArchive=Mock(return_value=archive))

        # Pass 1: discovers and imports both fed and nasdaq under one host config.
        with (
            patch.object(jobs, "import_module", return_value=mod),
            patch.object(jobs.subprocess, "run", side_effect=vdrive.subprocess_run),
        ):
            jobs.macro(root)
        self.assertEqual(
            imported_calls,
            [("fed", self.fed_sha), ("nasdaq", self.nasdaq_sha)],
        )
        summary_status = app.production.summary()["macro_import_status"]
        self.assertEqual(summary_status["mode"], "auto")
        self.assertEqual(summary_status["layout"], "standard")
        self.assertEqual(summary_status["state"], "imported")
        self.assertEqual(summary_status["sources"]["fed"]["last_imported_sha256"], self.fed_sha)
        self.assertEqual(
            summary_status["sources"]["nasdaq"]["last_imported_sha256"], self.nasdaq_sha
        )
        projection = root / "data/finance-state/macro/projection.sqlite"
        with closing(sqlite3.connect(projection)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 2)

        # Pass 2: repeat sync deduplicates both sources and preserves last_imported_sha256.
        imported_calls.clear()
        with (
            patch.object(jobs, "import_module", return_value=mod),
            patch.object(jobs.subprocess, "run", side_effect=vdrive.subprocess_run),
        ):
            jobs.macro(root)
        self.assertEqual(imported_calls, [])
        pass2 = app.production.summary()["macro_import_status"]
        self.assertEqual(pass2["state"], "no_new_packages")
        self.assertEqual(pass2["sources"]["fed"]["deduplicated"], 1)
        self.assertEqual(pass2["sources"]["nasdaq"]["deduplicated"], 1)
        self.assertEqual(pass2["sources"]["fed"]["last_imported_sha256"], self.fed_sha)

        # Pass 3: remote adds new supported source bls + unknown/conflicting/malformed items.
        bls_sha, bls_zip = _make_seed_zip("bls", edition="2026-01-15")
        conflict_sha, conflict_zip = _make_seed_zip(
            "fed", edition="2026-01-16", stream_source="bls"
        )
        bad_schema_sha, bad_schema_zip = _make_seed_zip(
            "nasdaq", edition="2026-01-16", schema="wrong-seed.v1"
        )
        macro_children = self.tree["children"]["data"]["children"]["macro"]["children"]
        fund_children = self.tree["children"]["data"]["children"]["fundamentals"]["children"]
        macro_children["bls"] = {
            "id": "folder-macro-bls",
            "children": {
                "0" * 64 + ".zip": {
                    "id": "file-bls-mismatch",
                    "mime": "application/zip",
                    "bytes": bls_zip,
                },
                "autorun.sh": {
                    "id": "file-bls-script",
                    "mime": "text/x-shellscript",
                    "bytes": b"#!/bin/sh\nexit 99\n",
                },
                f"{bls_sha}.zip": {
                    "id": "file-bls-valid",
                    "mime": "application/zip",
                    "bytes": bls_zip,
                },
            },
        }
        macro_children["unknown_vendor"] = {"id": "folder-unknown", "children": {}}
        macro_children["nasdaq"] = {"id": "folder-dup-nasdaq", "children": {}}
        macro_children["readme.txt"] = {"id": "file-stray", "bytes": b"ignore"}
        fund_children["fed"] = {"id": "folder-wrong-cat", "children": {}}
        macro_children["fed"]["children"][f"{conflict_sha}.zip"] = {
            "id": "file-fed-conflict",
            "mime": "application/zip",
            "bytes": conflict_zip,
        }
        fund_children["nasdaq"]["children"][f"{bad_schema_sha}.zip"] = {
            "id": "file-nasdaq-badtype",
            "mime": "application/zip",
            "bytes": bad_schema_zip,
        }

        with (
            patch.object(jobs, "import_module", return_value=mod),
            patch.object(jobs.subprocess, "run", side_effect=vdrive.subprocess_run),
        ):
            jobs.macro(root)

        self.assertEqual(imported_calls, [("bls", bls_sha)])
        pass3 = app.production.summary()["macro_import_status"]
        self.assertEqual(pass3["sources"]["bls"]["status"], "imported")
        self.assertEqual(pass3["sources"]["bls"]["last_imported_sha256"], bls_sha)
        self.assertEqual(pass3["sources"]["fed"]["last_imported_sha256"], self.fed_sha)
        self.assertEqual(pass3["sources"]["nasdaq"]["last_imported_sha256"], self.nasdaq_sha)
        anomaly_reasons = {item["reason"] for item in pass3["anomalies"]}
        self.assertLessEqual(
            {
                "unknown_source",
                "source_conflict",
                "unexpected_file",
                "invalid_package_name",
                "checksum_mismatch",
                "invalid_package_type",
            },
            anomaly_reasons,
        )
        with closing(sqlite3.connect(projection)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 3)


if __name__ == "__main__":
    unittest.main()
