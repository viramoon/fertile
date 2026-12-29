"""Private option follow worker. Invented grants and a disposable ledger, no market connections."""

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import diagnostic_events
import healthwatch
import production_backfill as health
import supervision as ctl
import systemd_units as units

WRITER = "finance-options"
RADAR = "finance-api"
ENABLE = "FERTILE_ENABLE_OPTION_HISTORY"
RELEASE = os.environ.get("FERTILE_OPTION_TEST_RELEASE")
TEST_PATH = os.environ.get("PATH", os.defpath)


class Options(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.release = self.root / "releases" / ("b" * 40)
        self.data = self.root / "data"
        self.runtime = self.root / "config/runtime.env"
        for directory in ("data", "config", "run", "secrets"):
            (self.root / directory).mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, {"PATH": os.defpath}, clear=True))
        self.enterContext(patch.object(ctl, "ROOT", self.root))
        self.enterContext(patch.object(ctl, "RUN", self.root / "run"))
        self.enterContext(patch.object(ctl, "LOGS", self.root / "logs"))
        self.enterContext(patch.object(ctl, "SNAPSHOT", self.root / "run/services.json"))
        self.enterContext(patch.object(ctl, "CONF", self.root / "run/supervisord.conf"))
        self.manifest = self.release / "fertile/deploy/services.yaml"
        self.manifest.parent.mkdir(parents=True)
        shutil.copy(REPO / "deploy/services.yaml", self.manifest)
        for name in (
            "bin/finance-api", "finance/scripts/finance-options", "runtime/venv/bin/python",
            "finance/python/fertile_finance/runtime/options.py", "finance/sql/option-research.sql",
            "fertile/scripts/ibkr_config.py", "fertile/scripts/prepare-web-db.sql",
        ):
            file = self.release / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch(mode=0o700)
        (self.root / "current").symlink_to(self.release)
        self.config = self.root / "secrets/option-history.json"
        self.radar = self.root / "secrets/market-radar.yaml"
        self.grant = dict(
            source="thetadata", product="options", license="private-synthetic",
            display_live=True, record_local=True, derive_non_display=True, backup_personal_drive=False,
        )
        self.options = dict(
            license=self.grant["license"], focus=["EXAMPLE"], display_live=True, record_local=True,
            derive_non_display=True, min_free_mb=128,
        )
        self.private(self.config, self.options)
        self.private(self.radar, dict(theta=dict(access=self.grant, history_only=True)))
        self.enable()

    def enable(self, value="1", *, radar="1", source="ib"):
        self.runtime.write_text(
            f"FERTILE_MARKET_SOURCE={source}\nFERTILE_ENABLE_MARKET_RADAR={radar}\n{ENABLE}={value}\n"
        )

    def private(self, file, document):
        file.write_text(json.dumps(document))
        file.chmod(0o600)

    def plan(self):
        return ctl.build_plan(names={RADAR, WRITER, "healthwatch"})

    def worker(self):
        return self.plan()["services"][WRITER]

    def test_default_and_radar_alone_have_no_option_mount_or_private_dependency(self):
        self.runtime.unlink()
        self.config.unlink()
        for radar in ("0", "1"):
            with self.subTest(radar=radar):
                services = self.plan()["services"]
                self.assertEqual(services[WRITER]["skip"], "disabled")
                self.assertEqual(services[WRITER]["volumes"], {})
                self.assertNotIn("option_generation", services[RADAR])
                self.assertEqual(services["healthwatch"]["env"]["FERTILE_OPTION_PROBE"], "0")
                self.runtime.write_text("FERTILE_ENABLE_MARKET_RADAR=1\n")

    def test_requires_boolean_opt_in_network_mode_radar_and_compatible_release(self):
        for value, radar, source in (("yes", "1", "ib"), ("1", "0", "ib"), ("1", "1", "replay")):
            self.enable(value, radar=radar, source=source)
            with self.assertRaises(ValueError):
                self.plan()
        self.enable()
        manifest = json.loads(self.manifest.read_text())
        manifest["services"] = [r for r in manifest["services"] if r["name"] != WRITER]
        self.manifest.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "no option history service"):
            self.plan()
        self.enable("0")
        self.assertNotIn(WRITER, self.plan()["services"])

    def test_preflight_does_not_open_the_writer_or_disclose_grants(self):
        plan = self.plan()
        self.assertNotIn(self.grant["license"], json.dumps(plan))
        service = plan["services"][WRITER]
        self.assertFalse(service["skip"])
        self.assertEqual(service["command"][1:], [
            "--config", str(self.config), "--data-root", str(self.data), "sync", "--follow",
        ])
        self.assertEqual(service["volumes"], {str(self.data / "market-radar"): "rw"})
        self.assertFalse(any(k.startswith("IB_") or k in (
            "FINANCE_MARKET_RADAR_FILE", "FINANCE_ACCOUNTS_FILE"
        ) for k in service["env"]))
        with patch.object(ctl.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            ctl.preflight_option_radar(plan)
            ctl.preflight_observer(WRITER, service)
            self.assertEqual(run.call_args_list[0].args[0][-1], "check-market-radar")
            call = run.call_args_list[1]
            self.assertEqual(call.args[0][1:3], ["-I", "-B"])
            self.assertEqual(json.loads(call.kwargs["input"]), [self.grant["license"], 25503])
            self.assertNotIn("sync", call.args[0])
            self.assertNotIn(self.grant["license"], repr(call.args))
            self.assertFalse((self.data / "market-radar").exists())

    def test_pinned_reader_without_option_contract_cannot_start_with_worker(self):
        old = self.root / "releases" / ("e" * 40)
        manifest = old / "fertile/deploy/services.yaml"
        manifest.parent.mkdir(parents=True)
        rows = json.loads(self.manifest.read_text())
        rows["services"] = [item for item in rows["services"] if item["name"] != WRITER]
        manifest.write_text(json.dumps(rows))
        self.private(self.root / "config/service-releases.json",
                     dict(version=1, base=self.release.name, services={RADAR: old.name}))
        with self.assertRaisesRegex(ValueError, "pinned release"):
            self.plan()
        with self.assertRaisesRegex(ValueError, "pinned release"):
            ctl.build_plan(release=self.release, use_pins=True)

    def test_unsafe_files_and_replacement_rejected_by_both_launchers(self):
        current = self.worker()
        self.assertFalse(ctl.option_plan_changed(current))
        self.config.chmod(0o644)
        with self.assertRaises(ValueError):
            ctl.local_environment(current)
        with self.assertRaises(ValueError):
            ctl.preflight_observer(WRITER, self.worker())
        self.assertTrue(ctl.option_plan_changed(current))
        self.config.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "settings changed"):
            ctl.check_observer_restart(WRITER, current, self.plan())
        for file in (self.radar, self.config):
            old = self.plan()["services"]
            saved = file.with_suffix(".saved")
            file.rename(saved)
            file.symlink_to(saved)
            with self.assertRaises(ValueError):
                ctl.preflight_observer(WRITER, self.worker())
            file.unlink()
            os.link(saved, file)
            with self.assertRaises(ValueError):
                ctl.preflight_observer(WRITER, self.worker())
            saved.unlink()
            for name in (RADAR, WRITER):
                with self.assertRaises(ValueError):
                    ctl.local_environment(old[name])
        service = self.worker()
        self.enable("0")
        self.assertTrue(ctl.option_plan_changed(service))

    def test_preflight_refuses_invalid_grants_without_logging_yaml(self):
        replacements = [
            dict(source="local"), dict(product="underlying"), dict(display_live=False),
            dict(derive_non_display=False), dict(record_local=1), dict(backup_personal_drive=True),
        ]
        for bad in replacements:
            self.private(self.radar, dict(theta=dict(access={**self.grant, **bad})))
            service = self.worker()
            with patch.object(ctl.subprocess, "run") as run, self.assertRaises(ValueError) as err:
                ctl.preflight_observer(WRITER, service)
            run.assert_not_called()
            self.assertNotIn(self.grant["license"], str(err.exception))
        self.radar.write_text("theta: [never-display")
        with self.assertRaises(ValueError) as err:
            ctl.preflight_observer(WRITER, self.worker())
        self.assertNotIn("never-display", str(err.exception))

    def test_systemd_mount_and_joint_file_generation_must_stay_installed(self):
        mount = self.data / "market-radar"
        rendered = units.render(self.root, self.release.name, "worker", "worker", mounts={mount})
        folder = self.root / "units"
        folder.mkdir()
        plan = self.plan()
        generation = plan["services"][WRITER]["option_generation"]
        with patch.object(units, "UNIT_DIR", folder), patch.object(units, "mounted_paths", return_value={mount}):
            for name in (RADAR, WRITER):
                unit = units.service_unit(name)
                self.assertIn(generation, rendered[unit])
                self.assertIn(str(mount), rendered[unit])
                self.assertNotIn(self.grant["license"], rendered[unit])
                (folder / unit).write_text(rendered[unit])
                guards = units.installed_observation(self.root, unit, name)
                with patch.dict(os.environ, guards):
                    units.validate_configured_roots(plan, name)
                    os.environ["FERTILE_SYSTEMD_OPTION_GENERATION"] = "stale"
                    with self.assertRaisesRegex(ValueError, "option history"):
                        units.validate_configured_roots(plan, name)
            self.private(self.config, dict(self.options, minutes=True))
            for name in (RADAR, WRITER):
                with self.assertRaisesRegex(ValueError, "option history"):
                    units.installed_observation(self.root, units.service_unit(name), name)
        (self.release / "finance/scripts/finance-options").unlink()
        with self.assertRaisesRegex(ValueError, "no option history"):
            units.render(self.root, self.release.name, "worker", "worker", mounts=set())

    def test_process_alone_never_implies_healthy_recording(self):
        self.assertIn("options:collection", diagnostic_events.PROBES)
        self.assertIn("service:finance-options:process", diagnostic_events.PROBES)
        service = dict(state="RUNNING", pid=51)
        read = lambda: healthwatch.option_collection(self.root, service)
        self.assertEqual(read()["state"], "failed")
        folder = self.data / "market-radar"
        folder.mkdir(mode=0o700)
        path = folder / "options-v1.sqlite"
        path.touch(mode=0o600)
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE option_health(id,pid,updated_ns,min_free_mb,blocked,retrying,due,pending)")
            now = time.time_ns()
            for pid, stamp, minimum, blocked, retries, ok in (
                (51, now, 128, 0, 0, True), (51, now, 128, 1, 0, False),
                (51, now, 128, 0, 3, False), (99, now, 128, 0, 0, False),
                (51, now - 301_000_000_000, 128, 0, 0, False),
                (51, now + 301_000_000_000, 128, 0, 0, False),
                (51, now, 128, "untrusted", 0, False),
            ):
                with db:
                    db.execute("DELETE FROM option_health")
                    db.execute("INSERT INTO option_health VALUES(1,?,?,?,?,?,50,10)",
                               (pid, stamp, minimum, blocked, retries))
                state = read()
                self.assertEqual(state["state"], "ok" if ok else "failed")
                self.assertNotIn("untrusted", str(state))
                if ok:
                    self.assertEqual((state["due"], state["pending"]), (50, 10))
                    for suffix in ("-wal", "-journal", "-shm"):
                        file = path.with_name(path.name + suffix)
                        file.touch()
                        file.chmod(0o644)
                        self.assertEqual(read()["state"], "failed")
                        file.unlink()
                    with patch.object(healthwatch.shutil, "disk_usage") as space:
                        space.return_value.free = 0
                        self.assertEqual(read()["state"], "failed")
        path.chmod(0o644)
        self.assertEqual(read()["state"], "failed")

    def no_seed_ledger(self, release, env):
        # Reserve a non-listening loopback port for the paper client. No real
        # Gateway, config, or market data source is used in this test.
        reserved = self.enterContext(socket.socket())
        reserved.bind(("127.0.0.1", 0))
        access = dict(self.grant, source="ibkr", product="underlying", license="synthetic-ib")
        combined = self.root / "secrets/combined.yaml"
        self.private(combined, dict(
            json.loads(self.radar.read_text()), core=["EXAMPLE"],
            ib=dict(access=access, client_id=96, full_market=dict(references={"VIX": "2025-11-28"})),
        ))
        env.update(FINANCE_MARKET_RADAR_FILE=str(combined), IB_ACCOUNT_MODE="paper",
                   IB_GATEWAY_ADDRESS="127.0.0.1:" + str(reserved.getsockname()[1]))
        universe = self.root / "approved.csv"
        # The production importer refuses any group or other permissions,
        # including on a runner whose default umask is 0022.
        universe.touch(mode=0o600, exist_ok=False)
        universe.write_text("symbol,venue,asset\nEXAMPLE,NASDAQ,stock\n")
        init = subprocess.run([
            release / "finance/scripts/finance-ingest", "--data-root", self.data, "init",
            "--universe", universe, "--approved", "--no-seed", "--through", "2025-11-26",
            "--ib-license", access["license"],
        ], cwd=release, env=dict(PATH=os.defpath, FINANCE_PYTHON=str(release / "runtime/venv/bin/python")),
            capture_output=True, timeout=45)
        self.assertEqual(init.returncode, 0, init.stderr)
        # An independent, synthetic IB snapshot from the closing-minute
        # ledger. Readers must label it with the start of the minute.
        bars = json.dumps({"571": dict(open="11", high="12", low="10", close="11.25", volume="3.5")})
        with closing(sqlite3.connect(self.data / "market-radar/minutes-v1.sqlite")) as db, db:
            self.assertEqual(db.execute("SELECT seed_license FROM handoff").fetchone(), (None,))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone(), (0,))
            db.execute(
                """INSERT INTO jobs(day,symbol,asset,venue,source,state,cause,expected,actual,bars)
                   VALUES('2025-11-28','EXAMPLE','stock','NASDAQ','ibkr','retry','partial',210,1,?)""",
                (bars.encode(),),
            )

    def check_published_views(self, release):
        from t3b_integration import child, ephemeral_port, gateway, postgres

        plan = ctl.build_plan(release=release, names={RADAR, WRITER})
        api = plan["services"][RADAR]
        env = dict(ctl.local_environment(api), FINANCE_API_BIND_HOST="127.0.0.1",
                   TOKIO_WORKER_THREADS="2")
        self.no_seed_ledger(release, env)
        # Choose the API port after reserving the loopback paper endpoint.
        port = ephemeral_port()
        env["FINANCE_API_PORT"] = str(port)
        listening = f"finance-api listening on 127.0.0.1:{port}".encode()
        with (
            patch.dict(os.environ, {"PATH": TEST_PATH}),
            postgres(self.root) as database,
            child(api["command"], self.root, env, "option-api", lambda log: listening in log.splitlines()),
            gateway(release, self.root, database, f"http://127.0.0.1:{port}") as (web, token),
        ):
            path = "/api/v1/market/radar/"
            query = "root=EXAMPLE&session_date=2025-11-28"
            auth = {"Authorization": f"Bearer {token}"}
            matrix = path + "heatmap?" + query
            prints = path + "prints?" + query + "&expiry=2025-12-19&strike=101.5&right=C"
            audit = path + "reconciliation?root=EXAMPLE&start=2025-11-28&end=2025-11-28"
            minutes = (
                path + "coverage?symbol=EXAMPLE&start=2025-11-27&end=2025-12-01"
                "&expiry=2025-12-19&strike=101.500&right=C&detail=2025-11-28"
            )
            spot = path + "coverage?symbol=EXAMPLE&start=2025-11-28&end=2025-11-28&detail=2025-11-28"
            for endpoint in (matrix, prints, audit, minutes, spot):
                web.read(endpoint, expected=401)
            stock = web.read(spot, headers=auth)
            self.assertEqual(stock["asset"], "equity")
            self.assertEqual(stock["days"][0]["minutes"], "b" + "n" * 209)
            self.assertEqual([(r["minute"], r["close"], r["volume"]) for r in stock["bars"]],
                             [(570, "11.25", "3.5")])
            overview = web.read(minutes, headers=auth)
            self.assertEqual(overview["asset"], "option")
            self.assertEqual([d["state"] for d in overview["days"]],
                             ["closed", "checked", "closed", "closed", "unplanned"])
            # Half-day, a reported bar, explicit zero, missing, and a gap
            # despite OI having been collected on the following Monday.
            self.assertEqual(overview["days"][1]["minutes"], "bzn" + "n" * 207)
            self.assertEqual(overview["days"][4]["minutes"], "u" * 390)
            self.assertEqual(len(overview["bars"]), 1)
            bar = overview["bars"][0]
            self.assertEqual((bar["minute"], bar["close"], bar["volume"], bar["trades"]),
                             (570, "1.23456789", "9", "2"))
            put = web.read(minutes.replace("right=C", "right=P"), headers=auth)
            self.assertEqual(put["days"][1]["minutes"], "n" * 210)
            self.assertEqual(put["bars"], [])
            web.read(minutes.replace("&right=C", ""), headers=auth, expected=400)
            grid = web.read(matrix, headers=auth)
            self.assertFalse(grid["pending"])
            self.assertEqual(len(grid["cells"]), 1)
            cell = grid["cells"][0]
            self.assertEqual((cell["expiry"], cell["right"], cell["oi"]), ("2025-12-19", "C", "42"))
            self.assertIsNone(cell.get("change"))
            self.assertIsNone(cell.get("gex"))
            self.assertFalse(web.read(matrix + "&zero_dte=true", headers=auth)["cells"])
            tape = web.read(prints, headers=auth)
            self.assertEqual(tape["rows"], [])
            self.assertEqual(tape["history"][-1]["cell"]["oi"], "42")
            # The next session publishes another strike only. Keep the gap
            # visible, without counting it as evidence for this contract.
            gap = web.read(prints.replace("2025-11-28", "2025-12-01"), headers=auth)
            self.assertEqual([h["session_date"] for h in gap["history"]], ["2025-11-28", "2025-12-01"])
            self.assertEqual(gap["history"][-1]["cell"]["previous"], "42")
            self.assertIsNone(gap["history"][-1]["cell"].get("oi"))
            self.assertIsNone(gap["history"][-1]["cell"].get("change"))
            self.assertEqual(gap["observed"]["days"], 1)
            self.assertEqual(gap["observed"]["last"], "2025-11-28")
            receipt = web.read(audit, headers=auth)["sessions"][0]
            self.assertEqual(len(receipt["comparisons"]), 6)
            self.assertIsNone(receipt["comparisons"][0].get("coverage"))
            self.assertIsNone(receipt.get("interruptions"))

    @unittest.skipUnless(RELEASE, "requires an isolated built release")
    def test_packaged_worker_preflights_recovers_and_stops(self):
        allowed = Event()
        received = Event()
        body = (
            b"symbol,expiration,strike,right,timestamp,open_interest\n"
            b"EXAMPLE,2025-12-19,101.500,call,2025-11-28T06:30:00.000,42\n"
        )
        bars = (
            b"symbol,expiration,strike,right,timestamp,open,high,low,close,volume,count\n"
            b"EXAMPLE,2025-12-19,101.500,call,2025-11-28T09:30:00.000,1.1,2,1,1.23456789,9,2\n"
            b"EXAMPLE,2025-12-19,101.500,call,2025-11-28T09:31:00.000,0,0,0,0,0,0\n"
            b"EXAMPLE,2026-06-19,102.500,put,2025-11-28T09:32:00.000,1,1,1,1,3,2\n"
        )

        class Terminal(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                from urllib.parse import parse_qs, urlsplit

                received.set()
                route = urlsplit(self.path)
                params = parse_qs(route.query)
                minute_request = (
                    route.path == "/v3/option/history/ohlc"
                    and params.get("symbol") == ["EXAMPLE"]
                    and params.get("expiration") == ["*"] and params.get("interval") == ["1m"]
                    and params.get("date") == ["20251128"]
                    and params.get("start_time") == ["09:30:00.000"]
                    and params.get("end_time") == ["12:59:59.999"]
                )
                if not allowed.is_set() or not (
                    minute_request or route.path == "/v3/option/history/open_interest"
                ):
                    self.send_response(403)
                    self.end_headers()
                    return
                payload = bars if minute_request else body
                if "date=20251201" in self.path:
                    payload = body.replace(b"2025-11-28", b"2025-12-01").replace(b"101.500", b"102.500")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Terminal))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.options.update(
            http_port=server.server_port, daily_greeks=False, trade_quotes=False,
            ohlc="focus", intraday_ohlc=["EXAMPLE"],
        )
        self.private(self.config, self.options)
        self.private(self.radar, dict(theta=dict(
            access=self.grant, history_only=True, http_port=server.server_port,
        )))

        def prepare():
            plan = ctl.build_plan(release=Path(RELEASE).resolve(), names={RADAR, WRITER})
            ctl.preflight_option_radar(plan)
            service = plan["services"][WRITER]
            ctl.preflight_observer(WRITER, service)
            return service

        writer = prepare()
        self.assertFalse(received.is_set())
        self.assertFalse((self.data / "market-radar").exists())
        for override in (dict(license="different"), dict(http_port=1), dict(record_local=False)):
            self.private(self.config, {**self.options, **override})
            with self.assertRaisesRegex(ValueError, "option history preflight failed"):
                prepare()
        self.private(self.config, self.options)
        writer = prepare()
        launch = dict(env=ctl.local_environment(writer), cwd=writer["directory"],
                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        dates = ["--start", "2025-11-28", "--end", "2025-11-28"]

        # No production supervisor runs in this fixture. Exercise the real
        # admission file and worker with synthetic host capacity and source state.
        sampler = health.Backfill(self.root / "run/production")
        self.assertEqual(launch["env"]["FINANCE_BACKFILL_HEALTH"], str(sampler.path))

        def refresh():
            metrics = dict(
                cpu_bps=100, load_bps=200, memory=2**32, swap=0,
                disk=2**33, cache_disk=2**33, io_ms=1, clock_error=0,
            )
            with (
                patch.object(health, "cpu_ticks", side_effect=[(1,) * 8, (2,) * 8]),
                patch.object(health, "measure", return_value=metrics),
            ):
                sampler.reset()
                for _ in range(2):
                    sampler.next = 0
                    sampler.sample(
                        self.data, self.root / "cache", ibkr=False, theta=True,
                        databento=False if health.supported(Path(RELEASE)) else None,
                    )
            self.assertTrue(sampler.path.is_file())

        def command(*args, expected=0):
            response = subprocess.run(writer["command"][:-2] + list(args), timeout=30, **launch)
            self.assertEqual(response.returncode, expected, response.stderr)
            return json.loads(response.stdout.splitlines()[-1])

        def sync(expected=0):
            refresh()
            result = command("sync", "--limit", "1", expected=expected)
            self.assertEqual(result["attempted"], 1)
            return result

        self.assertEqual(command("plan", "--daily-only", *dates)["queued"], 1)
        self.assertFalse(received.is_set())
        paused = command("sync", "--limit", "1")
        self.assertEqual(paused["attempted"], 0)
        self.assertFalse(received.is_set())
        failed = sync(expected=2)
        self.assertEqual(failed["failures"], {"denied": 1})
        self.assertTrue(received.is_set())
        allowed.set()
        self.assertEqual(command("retry", "--all-denied", *dates)["requeued"], 1)
        self.assertFalse(sync()["failures"])
        self.assertEqual(command("status", *dates)["work"][0]["records"], 1)
        command("plan", "--daily-only", "--start", "2025-12-01", "--end", "2025-12-01")
        self.assertFalse(sync()["failures"])
        received.clear()
        command("plan", *dates)
        self.assertFalse(sync()["failures"])
        self.assertTrue(received.is_set())
        received.clear()
        self.check_published_views(Path(RELEASE).resolve())
        self.assertFalse(received.is_set(), "reading a view initiated a Terminal request")
        # Changing the basis of an existing projection cannot silently reuse it.
        self.private(self.config, {**self.options, "premium": "11111"})
        with self.assertRaisesRegex(ValueError, "option history preflight failed"):
            prepare()
        self.private(self.config, self.options)
        writer = prepare()
        stale = subprocess.run(
            writer["command"][:-2] + ["status", *dates], timeout=20, **launch,
        )
        self.assertEqual(stale.returncode, 1)
        self.assertNotIn(self.grant["license"].encode(), stale.stderr)
        launch["env"] = ctl.local_environment(writer)
        lock = self.data / "market-radar/options-writer.lock"
        lock.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "option history preflight failed"):
            prepare()
        lock.chmod(0o600)
        allowed.clear()
        received.clear()
        plan = ctl.build_plan(release=Path(RELEASE).resolve(), names={RADAR, WRITER})
        ctl.render(plan)
        argv = shlex.split(plan["supervisor_config"]["commands"][WRITER])
        refresh()
        with subprocess.Popen(argv, env={"PATH": os.defpath, "FERTILE_ROOT": str(self.root),
            "PYTHONDONTWRITEBYTECODE":"1"}, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                self.assertTrue(received.wait(20))
                current = healthwatch.option_collection(self.root, dict(state="RUNNING", pid=proc.pid))
                self.assertEqual(current["state"], "ok", current)
                prepare()  # read-only while the writer owns the lock
            finally:
                proc.terminate()
                logs, errors = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, errors)
        self.assertGreater(json.loads(logs.splitlines()[-1])["failures"]["denied"], 0)
        self.assertNotIn(b"EXAMPLE", logs + errors)
        self.assertNotIn(b"private-synthetic", logs + errors)
        self.assertTrue(command("status", *dates)["work"])

if __name__ == "__main__":
    unittest.main()
