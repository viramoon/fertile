"""Offline owner, maintenance and protocol tests. No vendor or account access."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import research_admission as a  # noqa: E402
import research_control  # noqa: E402
import research_routing as routing  # noqa: E402


def request(n=1, protocol=a.V4):
    return a.Request(protocol, a.name_hash(f"example-{n}"), f"{n:064x}")


DRIVE = a.HostedTarget("f" * 64, frozenset({"ibkr"}))
REVIEWED = dict(route_sha256=DRIVE.route_sha256, ibkr="d" * 64)


class Admission(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.home / "data").mkdir(mode=0o700)
        self.owner = a.enroll(self.home, "3", now=1)
        self.req = request()
        self.owner.publish(self.req, "2", 100, now=2)

    def test_backup_cannot_publish_or_replace_the_ledger_or_its_witness(self):
        import backup

        witness = self.home / a.WITNESS
        self.assertEqual(self.owner.witness, witness)
        files = (self.owner.path, witness)
        before = [file.read_bytes() for file in files]
        for file in files:
            with self.assertRaises(ValueError):
                backup.check_backup_path(file)
            with self.assertRaises(ValueError):
                backup.check_restore_tree(file.parent.parent)
        research = self.home / "data/research"
        for remote in (False, True):
            self.assertEqual(
                list(backup.payload_files(research, "research", remote=remote)), []
            )
        self.assertEqual([file.read_bytes() for file in files], before)

    def test_research_role_cannot_administer_production_admission(self):
        import node_runtime

        scripts = Path("release/fertile/scripts")
        data = Path("release/finance/python/fertile_finance/data_layer")
        for stem in ("research_control", "research_admission", "research_routing"):
            self.assertFalse(node_runtime.selected(scripts / (stem + ".py")))
        self.assertTrue(node_runtime.selected(scripts / "research_validation.py"))
        for stem in ("option_slice", "research_validity", "research_drive_snapshot"):
            self.assertTrue(node_runtime.selected(data / (stem + ".py")))
        self.assertFalse(node_runtime.selected(data / "option_history/nbbo.py"))
        self.assertFalse(node_runtime.selected(data / "option_history/terminal.py"))

    def test_publisher_binds_both_protocols_and_prevents_reapproval(self):
        self.assertFalse(self.owner.publish(self.req, "2.000000", 100, now=2))
        for req in (
            replace(self.req, protocol=a.V1),
            replace(request(2, a.V1), name=self.req.name),
            replace(self.req, name=request(2).name),
        ):
            with self.assertRaisesRegex(a.Refused, "identity_conflict"):
                self.owner.publish(
                    req,
                    "2",
                    100,
                    now=2,
                    hosted_use=REVIEWED if req.protocol == a.V1 else None,
                )
        with self.assertRaisesRegex(a.Refused, "identity_conflict"):
            self.owner.publish(self.req, "2", 101, now=2)
        for act in ("cancel", "revoke"):
            req = request(3 if act == "cancel" else 4, a.V1)
            self.owner.publish(req, "1", 50, now=3, hosted_use=REVIEWED)
            self.owner.control(req, act, now=3)
            self.owner.control(req, act, now=3)
            with self.assertRaisesRegex(a.Refused, "terminal_control"):
                self.owner.control(req, "resume", now=3)
            with self.assertRaisesRegex(a.Refused, "not_enabled"):
                self.owner.claim(req, "drive", "v1", now=3, ttl=1)

    def test_owner_binds_each_provider_and_route_to_the_private_approval(self):
        def apply(**fields):
            return research_control.apply(self.home, json.dumps(fields).encode(), now=4)

        req = request(5, a.V1)
        route = a.hosted_route(
            "a" * 64, "synthetic-in", "synthetic-data", "synthetic-out"
        )
        assert req.name == a.name_hash("example-5")
        meta = dict(protocol=a.V1, id="example-5", sha256=req.digest)
        public = dict(**meta, action="publish", limit="1", expires=90)
        with self.assertRaises(a.Refused):
            apply(**public)
        for wrong in (
            None,
            True,
            {},
            {"route_sha256": route},
            {"ibkr": "d" * 64},
            dict(route_sha256=route, ibkr=True),
            dict(route_sha256=route, ibkr="0" * 64),
            dict(route_sha256=route, ibkr=req.digest),
            dict(route_sha256=route, unknown="d" * 64),
            dict(route_sha256="invalid", thetadata="d" * 64),
        ):
            with self.subTest(wrong=wrong), self.assertRaises(a.Refused):
                apply(**public, hosted_use=wrong)
        use = dict(route_sha256=route, ibkr="d" * 64, thetadata="e" * 64)
        self.assertEqual(apply(**public, hosted_use=use)["state"], "unclaimed")
        result = apply(**public, hosted_use=dict(reversed(list(use.items()))))
        self.assertEqual(apply(**meta, action="status"), result)
        for private in use.values():
            self.assertNotIn(private, json.dumps(result))
        for changed in (dict(use, ibkr="c" * 64), dict(use, route_sha256="c" * 64)):
            with self.assertRaisesRegex(a.Refused, "identity_conflict"):
                apply(**public, hosted_use=changed)
        target = a.HostedTarget(route, frozenset({"ibkr", "thetadata"}))
        for mismatch in (
            None,
            replace(target, route_sha256="b" * 64),
            replace(target, sources=frozenset({"thetadata"})),
        ):
            with self.assertRaises(a.Refused):
                self.owner.claim(req, "drive", "worker", now=4, ttl=20, target=mismatch)
        self.assertEqual(self.owner.balance(now=4).held_micro_cu, 0)
        lease = self.owner.claim(req, "drive", "worker", now=4, ttl=20, target=target)
        self.assertEqual(lease.generation, 1)
        self.assertEqual(apply(**meta, action="revoke")["state"], "withdrawn")
        with self.assertRaisesRegex(a.Refused, "unexpected_hosted_use"):
            self.owner.publish(request(7), "1", 50, now=4, hosted_use=use)

    def test_workers_race_and_failed_prestart_lease_can_be_reassigned(self):
        both = threading.Barrier(2)

        def run(role):
            both.wait(10)
            try:
                return a.installation(self.home).claim(
                    self.req, role, "w", now=3, ttl=1
                )
            except a.Refused as exc:
                return str(exc)

        with ThreadPoolExecutor(2) as workers:
            results = list(workers.map(run, ("node", "managed")))
        self.assertEqual(results.count("claimed_or_final"), 1)
        (winner,) = [x for x in results if isinstance(x, a.Lease)]
        self.assertEqual(self.owner.balance(now=3).available_micro_cu, 1_000_000)
        successor = a.installation(self.home)
        current = successor.claim(self.req, "node", "w", now=4, ttl=1)
        self.assertEqual(current.generation, 2)
        for other in (winner, replace(current, worker="stale")):
            with self.assertRaisesRegex(a.Refused, "stale_lease"):
                self.owner.start(other, now=4)
        successor.start(current, now=4)
        with self.assertRaisesRegex(a.Refused, "stale_lease"):
            self.owner.start(current, now=4)
        with self.assertRaisesRegex(a.Refused, "claimed_or_final"):
            self.owner.claim(self.req, "managed", "retry", now=5, ttl=1)
        self.owner.control(self.req, "revoke", now=6)
        self.assertEqual(successor.balance(now=101).held_micro_cu, 2_000_000)

    def test_two_protocols_compete_for_funds_release_and_meter_are_independent(self):
        other = request(2, a.V1)
        self.owner.publish(other, "1.000001", 50, now=2, hosted_use=REVIEWED)
        for req, role in ((self.req, "drive"), (other, "node")):
            with self.assertRaisesRegex(a.Refused, "wrong_role"):
                self.owner.claim(req, role, "w", now=2, ttl=1)
        lease = self.owner.claim(self.req, "node", "1", now=3, ttl=2)
        self.owner.start(lease, now=4)
        evidence = dict(receipt_sha="a" * 64, meter_sha="b" * 64, charged="1.999999")
        with self.assertRaisesRegex(a.Refused, "release_required"):
            self.owner.settle(self.req, 1, now=5, **evidence)
        self.assertTrue(self.owner.released(self.req, 1, "a" * 64, now=6))
        self.assertFalse(self.owner.released(self.req, 1, "a" * 64, now=6))
        with self.assertRaisesRegex(a.Refused, "release_conflict"):
            self.owner.released(self.req, 1, "b" * 64, now=6)
        with self.assertRaisesRegex(a.Refused, "budget_exhausted"):
            self.owner.claim(other, "drive", "1", now=7, ttl=2, target=DRIVE)
        self.assertTrue(self.owner.settle(self.req, 1, now=8, **evidence))
        self.assertFalse(self.owner.settle(self.req, 1, now=8, **evidence))
        with self.assertRaisesRegex(a.Refused, "meter_conflict"):
            self.owner.settle(self.req, 1, now=8, **dict(evidence, charged="1"))
        new = self.owner.claim(other, "drive", "1", now=8, ttl=1, target=DRIVE)
        self.owner.start(new, now=8)
        with self.assertRaisesRegex(a.Refused, "release_reused"):
            self.owner.released(other, 1, "a" * 64, now=9)
        self.owner.released(other, 1, "c" * 64, now=9)
        with self.assertRaisesRegex(a.Refused, "meter_reused"):
            self.owner.settle(other, 1, now=9, **dict(evidence, receipt_sha="c" * 64))
        self.owner.settle(
            other,
            1,
            now=9,
            receipt_sha="c" * 64,
            meter_sha="d" * 64,
            charged="2.000001",
        )
        self.assertEqual(self.owner.balance(now=9), a.Balance(3_000_000, 0, 4_000_000))
        self.assertEqual(self.owner.balance(now=9).available_micro_cu, -1_000_000)

    def test_pause_resume_retries_and_rollback(self):
        first = self.owner.claim(self.req, "node", "job", now=3, ttl=90)
        self.owner.control(self.req, "pause", now=4)
        self.assertEqual(self.owner.balance(now=4).held_micro_cu, 0)
        self.owner.control(self.req, "resume", now=4)
        second = self.owner.claim(self.req, "managed", "job", now=5, ttl=300)
        with self.assertRaisesRegex(a.Refused, "stale_lease"):
            self.owner.start(first, now=5)
        with self.assertRaisesRegex(a.Refused, "clock_rollback"):
            self.owner.start(second, now=4)
        self.assertTrue(self.owner.status(self.req, now=100)["expired"])
        with self.assertRaisesRegex(a.Refused, "not_enabled"):
            self.owner.start(second, now=100)
        self.assertEqual(self.owner.balance(now=100).held_micro_cu, 0)

    def test_control_is_private_bounded_and_not_a_way_to_claim(self):
        for value in (
            1,
            1.0,
            True,
            None,
            "0.0000001",
            "00",
            "1e3",
            " 1",
            "1.1 ",
            "NaN",
            "-1",
            "1.",
        ):
            with self.assertRaises(a.Refused):
                a.cu(value)

        def control(**fields):
            return research_control.apply(self.home, json.dumps(fields).encode(), now=4)

        meta = dict(protocol=a.V4, id="example-1", sha256=self.req.digest)
        self.assertEqual(control(action="status", **meta)["state"], "unclaimed")
        self.assertEqual(control(action="pause", **meta)["control"], "paused")
        self.assertEqual(control(action="resume", **meta)["control"], "enabled")
        for extra in (
            dict(action="claim"),
            dict(action="publish", worker=True),
            dict(action="start"),
            dict(action="balance"),
        ):
            with self.assertRaises(a.Refused):
                control(**meta, **extra)
        with self.assertRaises(a.Refused):
            research_control.apply(
                self.home, b'{"action":"pause","action":"balance"}', now=4
            )
        self.assertEqual(control(action="balance")["available_micro_cu"], 3_000_000)
        with self.assertRaisesRegex(a.Refused, "already_enrolled"):
            control(action="initialize", limit="5000")

    def test_maintenance_and_lost_or_replaced_authority_are_not_fresh_accounts(self):
        fd = os.open(self.owner.root, os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                self.owner.balance(now=3)
        finally:
            os.close(fd)
        self.owner.path.chmod(0o644)
        with self.assertRaisesRegex(a.Refused, "unsafe_authority"):
            self.owner.balance(now=3)
        self.owner.path.chmod(0o600)
        witness = self.home / a.WITNESS
        witness.write_bytes(b"0" * 64)
        with self.assertRaisesRegex(a.Refused, "authority_changed"):
            self.owner.balance(now=3)
        witness.unlink()
        with self.assertRaises(FileNotFoundError):
            self.owner.balance(now=3)
        with self.assertRaisesRegex(a.Refused, "already_enrolled"):
            a.enroll(self.home, "100", now=3)
        self.owner.path.rename(self.home / "displaced")
        self.owner.path.symlink_to(self.home / "displaced")
        with self.assertRaisesRegex(a.Refused, "unsafe_authority"):
            self.owner.balance(now=3)

    def test_unbound_hosted_plan_cannot_allocate_or_consume(self):
        from types import SimpleNamespace

        plan = SimpleNamespace(request_id="example-1", key=self.req.digest)
        held = routing.hold_plan(self.home, plan, now=4)
        self.assertEqual(
            (held.status, held.route, held.colab_sessions_allocated),
            ("program_required", "blocked", 0),
        )
        self.owner.control(self.req, "cancel", now=5)
        self.assertEqual(routing.hold_plan(self.home, plan, now=5).status, "cancelled")
        self.assertEqual(self.owner.balance(now=5).held_micro_cu, 0)
        self.assertEqual(routing.hold_plan(self.home, plan, now=100).status, "expired")


if __name__ == "__main__":
    unittest.main()
