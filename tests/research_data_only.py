"""Owner, writer, SDK and private projection with three offline Drive replicas."""

from contextlib import nullcontext
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from time import time_ns
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts"))
import production_data_only as owner
from host_config import write
from production_jobs import research_snapshot
from production_market import publish_minutes

import test_research_market_inputs as stock
from fertile_finance.data_layer import research_drive_snapshot as snap
from fertile_finance.runtime.strategy_lab import dispatch
from fertile_finance.runtime.unified import Workspace, Source
from fertile_finance.runtime.unified.feedback import record

Volume = snap.LocalDirectoryTransport


class Owner(unittest.TestCase):
    def setUp(self):
        self.root = root = Path(self.enterContext(TemporaryDirectory())).resolve()
        private = root / "secrets/production"
        work = root / "run/production"
        base = root / "data/market-radar"
        for folder in (private, work, base, root / "config"):
            folder.mkdir(mode=0o700, parents=True)
        self.inputs = f = stock.Inputs()
        self.addCleanup(f.doCleanups)
        with patch.object(stock.stock, "TemporaryDirectory", return_value=nullcontext(base)):
            f.setUp()
        self.policy = replace(f.policy, hosted_colab=False)
        self.work, self.private = work, private
        self.cutoff = stock.stock.CLOSE + 1
        shutil.copyfile(base / "history", private / "history.json")
        shutil.copyfile(base / "defs.csv", private / "definitions.csv")
        for file in private.iterdir():
            file.chmod(0o600)
        self.settings = dict(unmetered_only=True, series=["summary", "daily"],
                             history_start=dict(summary="2025-01-01", daily="2025-01-01"))
        write(private / "equities.json", owner.encode(self.settings))
        self.inbox = Volume(root / "in")
        self.outbox = Volume(root / "out")
        self.lab = Volume(root / "lab").root
        write(root / "config/runtime.env", (
            f"FERTILE_LAB_ROOT={self.lab}\nWEB_STRATEGY_LAB_PYTHON=/opt/isolated/bin/python\n"
        ).encode())
        self.ws = Workspace(Volume(root / "agent").root)
        self.desk = self.ws.data_requests(inbox=self.inbox, outbox=self.outbox, development=f.dev)
        self.spec = dict(
            rclone_config=str(private / "not-used"),
            data_only=dict(inbox="requests-uid", outbox="receipts-uid", new_history=True,
                           feedback=True, enabled=True),
        )

    def tick(self):
        endpoints = {"market-in": self.inbox, "market-out": self.outbox}

        class Replica(snap.RcloneScopedDriveTransport):
            def __new__(cls, name, *args, **kwargs):
                return endpoints[name]

        self.inputs.refresh()
        write(self.work / "backfill.json", self.inputs.health.read_bytes())
        with patch.object(snap, "RcloneScopedDriveTransport", Replica):
            status = owner.tick(self.root, self.spec, self.inputs.publisher, self.cutoff,
                                {"databento": self.policy}.__getitem__)
        self.assertEqual(status["state"], "checked")
        self.assertFalse(Volume(self.inputs.base / "holdout").list_files())
        return status

    def deliver(self):
        with patch.object(stock.stock, "CLOSE", time_ns() - 3 * stock.storage.DAY):
            self.inputs.ingest("summary")

    def test_request_collect_resume_and_feedback_without_compute(self):
        ticket = self.desk.ensure("idea", **stock.line())["ticket"]
        self.assertEqual(self.tick()["pending"], 1)
        self.assertEqual(len(self.inputs.interests()), 1)
        self.assertEqual(self.desk.resume(ticket)["code"], "missing")
        self.deliver()
        self.assertEqual(self.tick()["ready"], 1)
        result = self.desk.resume(ticket)
        self.assertEqual(result["rows"], 210)
        self.assertEqual(result["usage"], "observations_only")
        source = Source(**result["source"])
        self.assertTrue(self.ws.audit(source, require_cleaning=True)["cleaning"])
        self.assertFalse(self.ws.datasets()[0]["hosted_colab"])
        self.assertFalse(self.inputs.interests())
        self.assertEqual(self.tick()["ready"], 0)
        clear = dict(status="clear", observation="Checked coverage", impact="", follow_up="")
        record(self.ws.root, dict(
            schema="research-feedback.v1", kind="descriptive", study="idea", round=1,
            failure_count=0, feedback=dict(framework=clear, data=clear)
        ), outgoing=self.inbox)
        self.assertEqual(self.tick()["imported"], 1)
        self.assertEqual(self.tick()["imported"], 0)
        view = dispatch(self.lab, "feedback", {})
        self.assertEqual(view["rounds"], 1)
        self.assertEqual(view["transfers"][0]["state"], "ready")
        self.assertNotIn("EXAMPLE", json.dumps(view))

        # A later routine export may see pre-existing MINI rows. A newly registered
        # SUMMARY partition must never be exported again, including after opt-out.
        self.inputs.ingest("mini")
        published = []
        publish_minutes(self.private, self.inputs.base, self.inputs.base / "publisher",
                        self.policy, time_ns(), "synthetic", lambda *args, **kw: published.append(args))
        self.assertEqual(len(published), 1)

    def test_scheduled_snapshot_job_uses_regular_writer_without_hosted_compute(self):
        base = self.inputs.base
        spec = dict(
            self.spec,
            schema="production-research-snapshot.v1",
            dev_remote="research-dev", dev_folder_id="synthetic-development",
            holdout_remote="research-holdout", holdout_folder_id="synthetic-holdout",
            state_dir=str(base / "publisher"), dev_cutoff_ns=self.cutoff,
            sources=dict(databento=dict(
                license_id="synthetic", cross_device=True, hosted_colab=False,
                derive_allowed=True, display_allowed=False, expires_at_ns=str(4102444800 * 10**9),
            )),
        )
        write(self.private / "research-snapshot.json", owner.encode(spec))
        endpoints = {"market-in": self.inbox, "market-out": self.outbox,
                     "research-dev": self.inputs.dev, "research-holdout": Volume(base / "holdout")}

        class Replica(snap.RcloneScopedDriveTransport):
            def __new__(cls, name, *args, **kwargs):
                return endpoints[name]

        ticket = self.desk.ensure("scheduled", **stock.line())["ticket"]
        self.inputs.refresh()
        write(self.work / "backfill.json", self.inputs.health.read_bytes())
        with patch.object(snap, "RcloneScopedDriveTransport", Replica):
            research_snapshot(self.root)
            self.assertEqual(owner.summary(self.work)["pending"], 1)
            self.assertEqual(len(self.inputs.interests()), 1)
            # Unequal windows reveal an off-by-one error that constant volumes cannot.
            minute = stock.stock.minute
            with patch.object(stock.stock, "minute", side_effect=lambda n: minute(n, n + 1)):
                self.deliver()
            research_snapshot(self.root)
            self.assertEqual(owner.summary(self.work)["ready"], 1)
            result = self.desk.resume(ticket)
            self.assertEqual((result["state"], result["rows"]), ("ready", 210))
            self.assertIsNone(result["late_for_next_open"])
            self.assertEqual(result["received_after_event"], 210)
            bars = self.ws.query(Source(**result["source"])).rows()
            volume = [Decimal(row["volume_qty"]) for row in bars]
            self.assertEqual(volume, list(range(1, 211)))
            self.assertEqual((sum(volume[:30]), sum(volume[-30:])), (465, 5865))
            research_snapshot(self.root)
            self.assertFalse(endpoints["research-holdout"].list_files())
            self.assertFalse(self.inputs.interests())
            self.assertEqual(len(self.ws.datasets()), 1)

    def test_out_of_scope_never_prioritizes_the_collector(self):
        settings = dict(self.settings, history_start=dict(summary="2025-07-07"))
        write(self.private / "equities.json", owner.encode(settings))
        ticket = self.desk.ensure("late", **stock.line())["ticket"]
        self.assertEqual(self.tick()["blocked"], 1)
        self.assertEqual(self.desk.resume(ticket)["code"], "permission")
        self.assertFalse(self.inputs.interests())


if __name__ == "__main__":
    unittest.main()
