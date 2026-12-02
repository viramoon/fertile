"""Verify that the locked components contain the prerequisites for T3c."""

from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class T3cContractTests(unittest.TestCase):
    def assert_in_gitlink(self, component, revisions):
        pin = subprocess.check_output(
            ["git", "rev-parse", f":{component}"], cwd=ROOT, text=True,
        ).strip()
        for delivery, revision in revisions.items():
            with self.subTest(delivery=delivery):
                result = subprocess.run(
                    ["git", "merge-base", "--is-ancestor", revision, pin],
                    cwd=ROOT / component, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, f"{component}@{pin} lacks {delivery} ({revision})\n{result.stderr}")

    def test_finance_includes_fci2_and_subscription_and_flow_sources(self):
        self.assert_in_gitlink("finance", {
            "FCI2": "7b874d78501b861a9bde527a7df644f748fec2d1",
            "F15": "e1c77c8abe12969247817a266c3bdbd3f3efcb87",
            "F16": "676dee8480ec998302282c86592fe8ab8c020482",
        })

    def test_web_includes_consumer_pin_demand_forwarding_and_flow_gateway(self):
        self.assert_in_gitlink("web", {
            "W14": "430997b331e2d8369266b494ea45591353661f7b",
            "W15": "87283ffa99ad36d1d57bdd44867741bc23eab247",
            "W16": "4aafb8c7ad66a5b75f42c1cdb6d8551bab5f3b00",
        })

    def test_frontend_includes_budget_silences_contract_and_live_flow(self):
        self.assert_in_gitlink("frontend", {
            "U8": "5ef631de4b7041b959af05920a3a82c0300111f6",
            "U9": "99803b63c1e5f95e9b5cc5e5a2ce05cbc0f4a2f1",
            "U10": "6b3562b119c87c8c944a54246a0576dd247af566",
            "U11": "92ca1e06e34d0236dcdb4e0e887e92ab2d058acc",
        })


if __name__ == "__main__":
    unittest.main()
