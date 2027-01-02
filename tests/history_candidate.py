"""Run with a candidate Finance on PYTHONPATH. Only a loopback HTTP fixture is used."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from threading import Thread
import time
import unittest
from unittest.mock import patch

import market_sources_test as fixture
import production_backfill as health
import production_policy as policy
from production_service import Production, Job
from host_config import read, write


class Candidate(unittest.TestCase):
    setUp = fixture.Sources.setUp
    invoke = fixture.Sources.invoke
    policy = fixture.Sources.policy

    def test_real_option_process_resumes_without_drive(self):
        import fertile_finance.data_layer.backfill as gate

        calls = []

        class Terminal(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                calls.append(self.path)
                self.send_response(472)
                self.end_headers()

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Terminal))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        release = self.root / "candidate"
        release.mkdir()
        (release / "finance").symlink_to(Path(gate.__file__).resolve().parents[3])
        self.app.strategy.release = release
        self.app.strategy.env["FINANCE_PYTHON"] = sys.executable
        owner = Production(self.app)
        self.addCleanup(owner.stop, "options")
        self.assertTrue(owner.unified)
        self.invoke("theta", value="synthetic-only")
        self.policy(theta="value", theta_items={"minute_ohlcv": {"enabled": False}})
        cfg = policy.current(self.cfg)
        self.assertFalse(cfg["drive_colab_enabled"] or cfg["archive_theta"])
        private = policy.materialize(self.cfg, cfg)
        cache = policy.cache_directory(self.cfg, cfg)
        # Keep the production executable and arguments. Only change the mock
        # Terminal port and bound the synthetic universe to one root and OI.
        path = private / "options.json"
        options = json.loads(read(path))
        self.assertEqual(options["ohlc"], "off")
        self.assertFalse(options["minute_ohlcv"])
        self.assertFalse(options["items"]["minute_ohlcv"]["enabled"])
        self.assertTrue(options["items"]["daily_oi"]["enabled"])
        options.update(
            http_port=server.server_port,
            focus=["SYN"],
            all_roots=False,
            all_details=False,
            ohlc="off",
            intraday_ohlc=[],
            history_start=None,
        )
        write(path, policy.encode(options))
        owner.jobs["terminal"] = Job("terminal")
        owner.required = set()
        real_job = owner.job

        def start(name, *args, **kwargs):
            if name == "options":
                return real_job(name, *args, **kwargs)
            return "running"

        metrics = dict(
            cpu_bps=9500,
            load_bps=200,
            memory=2**32,
            swap=0,
            disk=2**32,
            cache_disk=2**32,
            io_ms=1,
            clock_error=0,
        )
        with (
            patch.object(owner, "done", return_value=True),
            patch.object(owner, "job", side_effect=start),
            patch("production_service.listening", return_value=True),
            patch.object(health, "cpu_ticks", side_effect=[(i,) * 8 for i in range(4)]),
            patch.object(health, "measure", return_value=metrics),
        ):
            owner.schedule(cfg, private, cache)
            child = owner.jobs["options"].process
            self.assertIsNotNone(child)
            deadline = time.monotonic() + 25
            while not health.option_pressure(owner.ledger)[0]:
                self.assertIsNone(child.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            owner.backfill.next = 0
            owner.schedule(cfg, private, cache)
            self.assertEqual(
                gate.reason(owner.backfill.path, "thetadata", int(time.time())), "overloaded"
            )
            time.sleep(2.2)
            self.assertEqual(calls, [])
            metrics["cpu_bps"] = 100
            owner.backfill.next = 0
            owner.schedule(cfg, private, cache)
            self.assertIsNone(gate.reason(owner.backfill.path, "thetadata", int(time.time())))
            while not calls:
                self.assertIsNone(child.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            self.assertIn("/v3/option/history/open_interest?", calls[0])
            self.assertIs(owner.jobs["options"].process, child)


if __name__ == "__main__":
    unittest.main()
