"""No provider, secrets, release downloads, study submissions or paid sessions."""

from dataclasses import replace
from decimal import Decimal
import fcntl
import json
import os
from pathlib import Path
import sys
import sysconfig
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "scripts"), str(REPO / "tests")]

import node_runtime as node  # noqa: E402
import release_delivery_test as deployment  # noqa: E402
import research_admission as admission  # noqa: E402
import research_validation as check  # noqa: E402


class Validation(unittest.TestCase):
    def test_offline_node_keeps_checkpoint_helpers_without_launchers(self):
        layer = Path("release/finance/python/fertile_finance/data_layer")
        for allowed in (
            "collector_store",
            "watermark_io",
            "macro_dataset",
            "option_slice",
            "research_validity",
        ):
            self.assertTrue(node.selected(layer / f"{allowed}.py"), allowed)
        for blocked in (
            "option_history/terminal",
            "option_history/collect",
            "option_history/restore",
            "option_history/nbbo",
            "market_projector",
            "fred_collector",
            "official_sources",
            "databento_history",
            "paid_history",
            "history_ibkr",
            "download_yahoo_daily",
        ):
            self.assertFalse(node.selected(layer / f"{blocked}.py"), blocked)
        for name in ("research_control", "research_admission", "research_routing"):
            self.assertFalse(
                node.selected(Path(f"release/fertile/scripts/{name}.py")), name
            )

    def test_single_source_audit_is_distinct_from_missing_and_disagreement(self):
        basis = check.Basis(
            "XNYS/2026-06-09/RTH",
            "SYN",
            "split_adjusted",
            "shares",
            "1m",
            "bar_end_utc",
        )
        first = check.Observation("ibkr", basis, 1781011860000000000, Decimal("100.01"))
        other = replace(first, source="thetadata")
        self.assertEqual(check.crosscheck(first, None), "no_cross_source")
        self.assertEqual(check.crosscheck(first, first), "no_cross_source")
        self.assertEqual(check.crosscheck(first, other), "match")
        self.assertEqual(
            check.crosscheck(replace(first, value=None), other), "primary_missing"
        )
        self.assertEqual(
            check.crosscheck(first, replace(other, value=None)), "reference_missing"
        )
        self.assertEqual(
            check.crosscheck(first, replace(other, value=Decimal(0))), "disagree"
        )
        for field in vars(basis):
            with self.subTest(field=field):
                changed = replace(other, basis=replace(basis, **{field: "different"}))
                self.assertEqual(check.crosscheck(first, changed), "incomparable")
        for item in (
            replace(other, timestamp_ns=first.timestamp_ns + 1),
            replace(other, value=Decimal("NaN")),
        ):
            self.assertEqual(check.crosscheck(first, item), "incomparable")

    def test_independent_barriers_are_not_cleared_by_a_successful_session(self):
        # The clean control is only a unit test of the conjunction, never published.
        review = check.Review(
            ("ok",),
            "eligible",
            0,
            (32, 1),
            "local_cpu",
            "a" * 64,
            "a" * 64,
            2,
            authorized=True,
            released=True,
            synthetic=False,
        )
        self.assertEqual(review.blockers(), ())
        cases = (
            ("validation_only", dict(route="validation_only")),
            ("program_required", dict(route="program_required")),
            ("unverified_compute", dict(route="verified_complete")),
            ("empty_shard", dict(shards=(32, 0))),
            ("empty_shard", dict(shards=())),
            ("no_eligible_quote", dict(coverage="no_eligible_quote")),
            ("unverified_coverage", dict(coverage="unknown")),
            ("unresolved", dict(unresolved=6)),
            ("unresolved", dict(unresolved=False)),
            ("observation_missing", dict(observed_events=None)),
            ("output_unverified", dict(observed_output_sha256="b" * 64)),
            (
                "output_unverified",
                dict(expected_output_sha256=None, observed_output_sha256=None),
            ),
            ("not_authorized", dict(authorized=False)),
            ("capability_unavailable", dict(capabilities=("ok", "missing"))),
            ("release_unconfirmed", dict(released=False)),
            ("synthetic", dict(synthetic=True)),
        )
        for code, fields in cases:
            with self.subTest(code=code):
                self.assertEqual(replace(review, **fields).blockers(), (code,))
        combined = replace(
            review,
            synthetic=True,
            route="validation_only",
            unresolved=6,
            observed_events=None,
        )
        self.assertEqual(
            combined.blockers(),
            ("synthetic", "unresolved", "validation_only", "observation_missing"),
        )

    def test_missing_optional_native_release_does_not_require_a_broker_for_reads(self):
        with (
            patch.object(check, "_runtime", side_effect=AssertionError),
            patch.object(
                check.metadata,
                "version",
                side_effect=check.metadata.PackageNotFoundError,
            ),
        ):
            if (REPO / "finance/uv.lock").is_file():
                report = check.preflight("read")
                self.assertEqual(report["pyarrow"], "unavailable")
                self.assertNotIn("strategy_and_wheel", report)
        with patch.object(check, "import_module", side_effect=ImportError):
            self.assertEqual(
                check.preflight("strategy")["strategy_and_wheel"], "unverified"
            )
        with self.assertRaises(ValueError):
            check.preflight("trading")

    def test_reduced_node_is_checked_without_checkout_or_production_launchers(self):
        node = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / (
            "c" * 40
        )
        venv = node / "runtime/venv"
        executable = venv / "bin/python"
        site = venv / "lib/python3.12/site-packages"
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b"synthetic interpreter")
        site.mkdir(parents=True)
        (site / "lib.py").write_bytes(b"synthetic module")
        ident = check.release_identity
        target = {
            "arch": check.platform.machine(),
            "os": check.platform.system(),
            "python": check.platform.python_version(),
            "abi": sysconfig.get_config_var("SOABI"),
            "libc": os.confstr("CS_GNU_LIBC_VERSION"),
        }
        proof = node / "runtime/nautilus.json"
        proof.write_text(json.dumps({"sha256": "a" * 64, "inputs": {"target": target}}))
        manifest = {
            "format": 2,
            "fertile": node.name,
            "python_binary_sha256": ident.digest(executable),
            "python_site_sha256": ident.runtime_digest(venv),
            "nautilus": {"sha256": "a" * 64, "manifest_sha256": ident.digest(proof)},
        }
        expected = ident.fingerprint(manifest)
        with (
            patch.object(check, "SCRIPTS", node / "scripts"),
            patch.object(check.sys, "prefix", str(venv)),
            patch.object(check.sys, "executable", str(executable)),
            patch.object(check.metadata, "version", return_value="1.0"),
            patch.object(check, "import_module") as imported,
        ):
            for payload in (manifest, dict(manifest, release_id=expected)):
                (node / "manifest.json").write_text(json.dumps(payload))
                for wrong in (None, node.name, "b" * 64):
                    self.assertEqual(
                        check.preflight("read", release_id=wrong)["release"],
                        "unverified",
                    )
                self.assertEqual(
                    set(check.preflight("matrix", release_id=expected).values()), {"ok"}
                )
                self.assertEqual(
                    check.preflight("strategy", release_id=expected)[
                        "strategy_and_wheel"
                    ],
                    "unavailable",
                )
            imported.reset_mock()
            (site / "lib.py").write_bytes(b"unexpected change")
            self.assertEqual(
                check.preflight("read", release_id=expected)["release"], "unverified"
            )
            imported.assert_not_called()

    def test_native_origin_alone_is_insufficient_even_with_a_pinned_name(self):
        root = REPO / "synthetic-release"
        manifest = dict(format=2, release_id="a" * 64)
        with patch.object(
            Path, "read_bytes", return_value=json.dumps(manifest).encode()
        ):
            for release in (None, "b" * 64):
                with self.assertRaisesRegex(ValueError, "unapproved release"):
                    check._runtime(root, release, True)
            with self.assertRaisesRegex(ValueError, "unexpected interpreter"):
                check._runtime(root, "a" * 64, True)

    def test_changed_authority_or_active_writer_stops_automatic_rollback(self):
        box = deployment.PlatformAndState()
        self.addCleanup(box.doCleanups)
        box.setUp()
        runtime = deployment.runtime
        owner = admission.enroll(box.path, "2", now=1)
        tx = "b" * 32
        with patch.object(runtime.os, "sync"):
            expected = box.stopped_backup(tx)
            fd = os.open(owner.root, os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                with self.assertRaisesRegex(ValueError, "stop research services"):
                    runtime.restore(tx, expected)
            finally:
                os.close(fd)
            req = admission.Request(admission.V4, "1" * 64, "a" * 64)
            owner.publish(req, "1", 50, now=1)
            owner.claim(req, "node", "worker", now=1, ttl=20)
            with self.assertRaisesRegex(ValueError, "Drive coordinator changed"):
                runtime.restore(tx, expected)
            self.assertEqual(owner.status(req, now=1)["state"], "leased")


if __name__ == "__main__":
    unittest.main()
