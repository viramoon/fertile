"""Explicit smoke test with the candidate Finance package. All storage stays local."""

from datetime import date
import json
from pathlib import Path
import time
import unittest
from unittest.mock import patch

import market_sources_test as fixture
import production_jobs as jobs
import production_market as market
import production_policy as policy
from host_config import write, read


class Projection(unittest.TestCase):
    setUp = fixture.Sources.setUp
    invoke = fixture.Sources.invoke
    remote = fixture.Sources.remote
    policy = fixture.Sources.policy
    query = fixture.Sources.query

    def test_publication_and_replay(self):
        from fertile_finance.data_layer import databento
        from fertile_finance.data_layer.history_partitions import sessions, MINUTE

        d = date(2025, 7, 3)
        (session,) = sessions(d, d)
        self.remote()
        self.invoke("databento", value="fixture-api-key")
        self.policy(
            **fixture.GRANT,
            eq_cross_device=True,
            eq_l1=True,
            research_snapshot=True,
            research_dev="fixture-dev",
            research_holdout="fixture-holdout",
        )
        cfg = policy.current(self.cfg)
        private = policy.materialize(self.cfg, cfg)
        history_path = private / "history.json"
        history = json.loads(read(history_path))
        history["storage"] = {
            name: str(self.root / name) for name in ("primary", "backup")
        }
        for folder in history["storage"].values():
            Path(folder).mkdir(mode=0o700)
        write(history_path, policy.encode(history))
        settings = private / "equities.json"
        spec = private / "research-snapshot.json"
        target = json.loads(read(spec))
        self.assertNotIn("fixture-api-key", str(target))
        self.assertEqual(list(target["sources"]), ["databento"])
        target.update(
            local_dev_dir=str(self.root / "dev"),
            local_holdout_dir=str(self.root / "holdout"),
        )
        write(spec, policy.encode(target))

        ledger = self.owner.ledger
        # Parse the real live settings, without starting either provider client.
        with patch("fertile_finance.data_layer.databento_feed.sdk"):
            original, archive, selected, key, _ = databento._settings(
                ledger, settings, databento._Guard()
            )
        self.assertEqual(key, b"fixture-api-key")
        self.assertEqual(selected["mini"].identity, market.feed_id(cfg, "mini"))
        self.assertEqual(original["live"]["schemas"], ["ohlcv-1m", "mbp-1"])
        original.pop("live")
        original.pop("credential")
        file = private / "synthetic.csv"
        lines = ["dataset,symbol,instrument_id,ts_event,open,high,low,close,volume"]
        for i in range(210):
            ts = session.opens + i * MINUTE
            lines.append(
                f"EQUS.MINI,EXAMPLE,42,{ts},12000000001,12000000004,12000000000,12000000003,7"
            )
        write(file, "\n".join(lines).encode())
        original["files"] = [{"path": str(file), "series": "mini"}]
        write(settings, policy.encode(original))
        self.assertEqual(databento.run(ledger, settings)["published"], 1)
        self.assertEqual(self.query(use="replay")[0]["reason"], "observed")
        self.assertEqual(self.query(use="snapshot")[0]["reason"], "unpublished")
        self.assertFalse((ledger / "minutes-v1.sqlite").exists())
        if self.development:
            target["dev_cutoff_ns"] = time.time_ns()
            write(spec, policy.encode(target))
        jobs.research_snapshot(self.root)
        dev = list((self.root / "dev").rglob("*.parquet"))
        holdout = list((self.root / "holdout").rglob("*.parquet"))
        self.assertEqual(bool(dev), self.development)
        self.assertEqual(bool(holdout), not self.development)
        self.assertEqual(
            self.query(use="snapshot")[0]["reason"],
            "published" if self.development else "unpublished",
        )
        saved = {p: p.stat().st_mtime_ns for p in dev + holdout}
        jobs.research_snapshot(self.root)
        jobs.research_snapshot(self.root)
        self.assertEqual(saved, {p: p.stat().st_mtime_ns for p in dev + holdout})
        self.assertEqual(
            len(list(Path(target["state_dir"]).glob("equity-*.json"))),
            3 if self.development else 2,
        )

    development = True


class Holdout(Projection):
    development = False


if __name__ == "__main__":
    unittest.main()
