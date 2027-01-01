"""Offline backend & UI regression tests for #307 (independent IBKR Paper/Live reference market channel)."""

import io
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
from host_config import Refused, admin_token, initialize, private_dir  # noqa: E402
from host_holder import invoke as holder_invoke  # noqa: E402
from host_setup import Console  # noqa: E402
import production_policy as policy  # noqa: E402

PAPER_CHANNEL = {
    "mode": "paper",
    "account": "DU81001",
    "username": "synthetic-paper-user",
    "password": "synthetic-paper-pass",
}
LIVE_CHANNEL = {
    "mode": "live",
    "account": "U91002",
    "username": "synthetic-live-user",
    "password": "synthetic-live-pass",
}


class Terminal(io.StringIO):
    def isatty(self):
        return True


class IbkrMarketChannelSelectorTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        for name in ("run", "config", "data/replay", "cache"):
            (self.root / name).mkdir(parents=True)
        (self.root / "config/runtime.env").write_text(
            "FERTILE_MARKET_SOURCE=replay\nFERTILE_ENABLE_STRATEGY_SYNC=0\n",
            encoding="utf-8",
        )
        (self.root / "run/control.lock").touch(mode=0o600)
        self.private = private_dir(self.root / "secrets")
        self.release = self.root / "releases" / ("c" * 40)
        self.release.mkdir(parents=True)
        (self.release / "fertile").symlink_to(REPO)
        initialize(self.private, "production", Terminal())
        initialize(self.private, "initialize", Terminal())
        self.key = admin_token(self.private)
        self.app = Console(self.root, self.release)
        self.app.onboarding.enabled = True
        self.addCleanup(self.app.strategy.stop)
        self.session = self.app.authenticate("login", self.key)

    def dispatch(self, action, args, revision=None):
        rev = self.app.config.revision() if revision is None else revision
        return self.app.dispatch(action, args, rev, self.session)

    def test_switching_reference_market_channel_is_isolated_from_bindings_permits_and_collection_switches(self):
        with patch.object(self.app.onboarding, "request"):
            # Configure only Paper first
            self.dispatch("ibkr-channel", {"channel": "paper", "value": PAPER_CHANNEL})

            # Unconfigured Live channel cannot be selected for reference market
            with self.assertRaisesRegex(Refused, "account"):
                self.dispatch("ibkr-channel", {"channel": "live", "market": True})

            # Configure Live channel as well
            self.dispatch("ibkr-channel", {"channel": "live", "value": LIVE_CHANNEL})

            # Select Paper as reference market channel
            rev_before_paper = self.app.config.revision()
            r1 = self.dispatch("ibkr-channel", {"channel": "paper", "market": True})
            self.assertEqual(r1["status"]["marketChannel"], "paper")
            self.assertNotEqual(r1["status"]["revision"], rev_before_paper)

            # Stale revision is rejected (concurrency check preserved)
            with self.assertRaisesRegex(Refused, "changed"):
                self.dispatch(
                    "ibkr-channel",
                    {"channel": "live", "market": True},
                    revision=rev_before_paper,
                )
            self.assertEqual(self.app.config.market_channel, "paper")

            # Snapshot account/execution/collection invariants before switching Paper -> Live
            policy_before = policy.current(self.app.config)
            armed_before = dict(self.app.strategy.subaccounts.armed_channels)
            deadline_before = self.app.strategy.subaccounts.live_grant_deadline
            self.assertFalse(policy_before["ib"])
            self.assertFalse(armed_before["paper"])
            self.assertFalse(armed_before["live"])

            # Switch Paper -> Live, then Live -> Paper
            r2 = self.dispatch("ibkr-channel", {"channel": "live", "market": True})
            self.assertEqual(r2["status"]["marketChannel"], "live")
            self.assertEqual(policy.current(self.app.config), policy_before)
            self.assertEqual(self.app.strategy.subaccounts.armed_channels, armed_before)
            self.assertEqual(self.app.strategy.subaccounts.live_grant_deadline, deadline_before)

            r3 = self.dispatch("ibkr-channel", {"channel": "paper", "market": True})
            self.assertEqual(r3["status"]["marketChannel"], "paper")
            self.assertEqual(policy.current(self.app.config), policy_before)
            self.assertEqual(self.app.strategy.subaccounts.armed_channels, armed_before)

    def test_holder_socket_enforces_secondary_confirmation_for_market_channel_switch(self):
        binding = "a" * 64
        with patch.object(self.app.onboarding, "request"):
            self.dispatch("ibkr-channel", {"channel": "paper", "value": PAPER_CHANNEL})
            self.dispatch("ibkr-channel", {"channel": "live", "value": LIVE_CHANNEL})
            rev = self.app.config.revision()

            # Missing or wrong confirmation rejected via holder RPC
            for bad_confirm in (None, "wrong-admin-key"):
                with self.assertRaisesRegex(Refused, "auth"):
                    holder_invoke(
                        self.app,
                        {
                            "binding": binding,
                            "action": "ibkr-channel",
                            "args": {"channel": "live", "market": True},
                            "revision": rev,
                            "confirmation": bad_confirm,
                        },
                    )
            self.assertIsNone(self.app.config.market_channel)

            # Valid confirmation succeeds and returns server readback
            reply = holder_invoke(
                self.app,
                {
                    "binding": binding,
                    "action": "ibkr-channel",
                    "args": {"channel": "live", "market": True},
                    "revision": rev,
                    "confirmation": self.key,
                },
            )
            self.assertEqual(reply["status"]["marketChannel"], "live")

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_setup_js_ibkr_market_channel_selector(self):
        script = REPO / "tests/host_setup_ibkr_market_channel_js_test.mjs"
        result = subprocess.run(
            ["node", str(script)],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            msg=f"node test failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}",
        )
        self.assertIn("PASS #307", result.stdout)


if __name__ == "__main__":
    unittest.main()
