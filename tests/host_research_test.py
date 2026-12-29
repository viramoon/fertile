"""Only temporary files, isolated preflight and a fake unit manager."""

import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch, Mock

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "scripts"), str(REPO / "finance/python")]
from host_config import Config, Refused, write, private_dir, initialize, admin_token
from host_setup import Console
import host_research as console
from production_research_dispatcher import accepting, acknowledge


def payload():
    profile = ""
    for role in console.ROLES:
        scope = "drive.file" if role == "research-out" else "drive.readonly"
        authorization = json.dumps(
            dict(access_token="fake", refresh_token="only-example")
        )
        profile += f"[{role}]\ntype = drive\nroot_folder_id = synthetic-{role}\nscope = {scope}\ntoken = {authorization}\n"
    return dict(
        email="research@example.invalid",
        authorization=True,
        budget="8.1",
        threshold="1",
        sessions=1,
        drive=profile,
        policy="",
    )


class ConsoleTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for path in ("config", "run", "data", "release/runtime/venv/bin"):
            (self.root / path).mkdir(parents=True)
        (self.root / "config/runtime.env").write_text("FERTILE_MARKET_SOURCE=replay\n")
        self.release = self.root / "release"
        (self.release / "fertile").symlink_to(REPO)
        (self.release / "runtime/venv/bin/python").symlink_to(sys.executable)
        self.manager = console.Manager(Config(self.root), self.release)
        self.start = self.enterContext(
            patch.object(console, "start_service", return_value=True)
        )

    def heartbeat(self, age=0, active=0, outcomes=()):
        m = self.manager
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age))
        path = m.run / "dispatcher-status.json"
        write(
            path,
            json.dumps(
                dict(
                    status="healthy",
                    active_colab_sessions=active,
                    max_colab_sessions=1,
                    reaped_orphans=0,
                    last_orphan_reap_at=stamp,
                )
            ).encode(),
        )
        acknowledge(dict(status_json_path=path, cfg=m.profile()), True, outcomes)

    def test_only_fresh_aggregate_decisions_are_visible(self):
        m = self.manager
        m.save(payload())
        m.apply("research-enable", {})
        outcomes = [
            Mock(status="computation_verified"),
            Mock(status="hosted_license_required"),
            Mock(status="sensitive-provider-response"),
            Mock(status="settled"),
        ]
        self.heartbeat(outcomes=outcomes)
        state = m.status()
        self.assertEqual((state["verified"], state["blocked"]), (1, 2))
        self.assertIn("license_required", state["reasons"])
        self.assertIn("verification_failed", state["reasons"])
        self.assertNotIn("sensitive-provider", (m.run / "console-status.json").read_text())
        self.heartbeat(age=301, outcomes=outcomes)
        self.assertIsNone(m.status()["verified"])
        self.assertNotIn("license_required", m.status()["reasons"])

    def test_authentication_and_no_reflection(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True

        config = self.manager.config
        initialize(config.directory, "initialize", Terminal())
        (self.root / "run/control.lock").touch(mode=0o600)
        app = Console(self.root, self.release)
        key = admin_token(config.directory)
        session = app.authenticate("login", key)
        app.production = Mock()
        app.production.summary.return_value = {}
        for args in (payload(), dict(payload(), key="wrong")):
            with self.assertRaisesRegex(Refused, "auth"):
                app.dispatch("research-save", args, config.revision(), session)
        before = config.revision()
        result = app.dispatch(
            "research-save", dict(payload(), key=key), before, session
        )
        self.assertNotEqual(before, config.revision())
        self.assertTrue(result["status"]["researchV4"]["saved"])
        for s in (
            key,
            "only-example",
            "research@example.invalid",
            "synthetic-research",
        ):
            self.assertNotIn(s, json.dumps(result))
        with self.assertRaisesRegex(Refused, "changed"):
            app.dispatch("research-enable", dict(key=key), before, session)
        with self.assertRaisesRegex(Refused, "auth"):
            app.dispatch("research-enable", dict(key=key), config.revision(), "unknown")

    def test_real_preflight_no_allocation_and_restart(self):
        m = self.manager
        m.save(payload())
        self.assertIn("program_required", m.status()["reasons"])
        self.assertIn("grant_required", m.status()["reasons"])
        self.assertEqual(m.apply("research-preflight", {}), {"preflight": "local_only"})
        self.start.assert_not_called()
        cfg = m.profile()
        self.assertFalse(accepting(self.root, cfg["console_revision"]))
        m.apply("research-enable", {})
        self.assertTrue(accepting(self.root, cfg["console_revision"]))
        self.assertFalse(accepting(self.root, "1" * 32))
        self.assertFalse(m.status()["effective"])
        self.heartbeat()
        self.assertTrue(m.status()["effective"])
        self.assertTrue(m.status()["accepting"])
        restarted = console.Manager(Config(self.root), self.release)
        self.assertTrue(restarted.status()["enabled"])
        self.heartbeat(age=301)
        self.assertFalse(restarted.status()["effective"])
        self.assertIn("release_unknown", restarted.status()["reasons"])
        self.assertFalse((m.state / "colab_sessions.sqlite").exists())
        restarted.apply("research-disable", {})
        self.assertFalse(accepting(self.root, cfg["console_revision"]))
        self.assertFalse(restarted.status()["enabled"])
        self.assertFalse((self.root / "secrets/production.json").exists())

    def test_budget_no_authority_or_invalid_remote(self):
        p = payload()
        for changes in (
            dict(sessions=True),
            dict(budget="0.5"),
            dict(threshold="2e-1"),
            dict(authorization=False),
            dict(policy='{"schema":"study-policy-grant.v1"}'),
            dict(drive=p["drive"].replace("drive.readonly", "drive")),
            dict(drive=p["drive"].replace("drive.file", "drive")),
            dict(drive=p["drive"] + "arbitrary = command\n"),
        ):
            with self.subTest(change=list(changes)), self.assertRaises(ValueError):
                self.manager.save(dict(p, **changes))
        self.assertFalse(self.manager.path.exists())
        self.start.assert_not_called()

    def test_keep_stopped_if_start_denied_or_outstanding(self):
        m = self.manager
        m.save(payload())
        self.start.return_value = False
        with self.assertRaisesRegex(Refused, "research_service"):
            m.apply("research-enable", {})
        self.assertTrue(m.pause.exists())
        self.heartbeat(active=1)
        self.assertIn("reconcile", m.status()["reasons"])
        with self.assertRaisesRegex(Refused, "reconcile"):
            m.apply("research-enable", {})
        with sqlite3.connect(m.state / "colab_sessions.sqlite") as db:
            db.execute("CREATE TABLE colab_sessions(stopped_at INTEGER)")
            db.execute("INSERT INTO colab_sessions VALUES (NULL)")
        self.heartbeat(age=302)
        self.assertIn("reconcile", m.status()["reasons"])
        with self.assertRaisesRegex(Refused, "reconcile"):
            m.save(payload())

    def test_replaced_profile_during_listing_cannot_read_a_plan(self):
        from production_research_dispatcher import _poll_plans

        m = self.manager
        m.save(payload())
        m.apply("research-enable", {})
        self.heartbeat()
        fake = Mock()
        fake.console_profile = dict(
            cfg=m.profile(), status_json_path=m.run / "dispatcher-status.json"
        )

        def replace_profile(_):
            write(m.enabled, b"f" * 32)
            return ["plans/example.json"]

        fake.research_in.list_files.side_effect = replace_profile
        self.assertEqual(
            _poll_plans(fake, root=self.root, now_ts=None, offline=False), ([], 0)
        )
        fake.research_in.get_bytes.assert_not_called()
        self.assertFalse(m.status()["accepting"])

    def test_only_unstarted_expired_leases_stop_blocking(self):
        path = self.root / "admission-v1/research-admission-v1.sqlite3"
        path.parent.mkdir()
        db = sqlite3.connect(path)
        try:
            with db:
                db.execute("CREATE TABLE account(watermark)")
                db.execute("INSERT INTO account VALUES (?)", (99,))
                db.execute("CREATE TABLE attempts(state,deadline)")
                db.executemany(
                    "INSERT INTO attempts VALUES (?, ?)",
                    [("leased", 100), ("started", 99), ("released", 99)],
                )
        finally:
            db.close()
        for now, expected in ((99,3), (100,2), (101,2)):
            with patch("time.time", return_value=now):
                self.assertEqual(console.counters(self.root)["unsettled"], expected)

    def test_pause_does_not_poll_and_metering_is_not_release(self):
        from production_research_dispatcher import _poll_plans

        m = self.manager
        m.save(payload())
        self.heartbeat()
        fake = Mock()
        fake.console_profile = dict(
            cfg=m.profile(), status_json_path=m.run / "dispatcher-status.json"
        )
        self.assertEqual(
            _poll_plans(fake, root=self.root, now_ts=None, offline=False), ([], 0)
        )
        fake.research_in.list_files.assert_not_called()
        self.assertFalse(m.status()["accepting"])
        with sqlite3.connect(
            private_dir(m.state / "admission-v1") / "research-admission-v1.sqlite3"
        ) as db:
            db.execute("CREATE TABLE attempts(state TEXT)")
            db.execute("INSERT INTO attempts VALUES ('released')")
        self.assertIn("meter_pending", m.status()["reasons"])
        self.start.assert_not_called()

    def test_changed_credentials_and_holdout(self):
        m = self.manager
        write(
            m.config.production,
            json.dumps(dict(research_holdout="synthetic-research-in")).encode(),
        )
        with self.assertRaisesRegex(ValueError, "drive_folder"):
            m.save(payload())
        write(m.config.production, b"{}")
        m.save(payload())
        write(
            m.drive,
            console.remotes(payload()["drive"].replace("only-example", "changed")),
        )
        with self.assertRaisesRegex(Refused, "research_preflight"):
            m.preflight()


if __name__ == "__main__":
    unittest.main()
