"""Owner, writer, SDK and private projection with three offline Drive replicas."""

from configparser import ConfigParser
from contextlib import nullcontext
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import time_ns
from types import SimpleNamespace
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts"))
import production_market_requests as owner
import production_market as market
import production_policy as policy
from host_config import Config, Refused, decode, read, write
from production_jobs import research_snapshot
from production_market import publish_minutes

import test_research_market_inputs as stock
from fertile_finance.data_layer import research_drive_snapshot as snap
from fertile_finance.data_layer.task_demands import Blocked
from fertile_finance.runtime.strategy_lab import dispatch
from fertile_finance.runtime.unified import Evaluation, Workspace, Source
from fertile_finance.runtime.unified.feedback import record

Volume = snap.LocalDirectoryTransport


class OfflineDrive:
    """Keep the production remotes and exact SDK commands. Replace only the rclone process."""

    def __init__(self):
        self.files = {}
        self.writes = []

    def run(self, cmd, **kwargs):
        assert cmd[0] == "rclone" and "--drive-skip-shortcuts" in cmd
        name, key = next(value.split(":", 1) for value in cmd if ":" in value)
        config = ConfigParser(interpolation=None)
        config.read(cmd[cmd.index("--config") + 1])
        folder = cmd[cmd.index("--drive-root-folder-id") + 1]
        assert config[name]["root_folder_id"] == folder
        files = self.files.setdefault(folder, {})
        if cmd[1] == "copyto":
            assert name in ("submit", "market-out", "research-dev")
            if "--immutable" in cmd:
                assert key not in files
            files[key] = Path(cmd[2]).read_bytes()
            self.writes.append((name, key))
            if name == "submit":
                # The remote committed the object. Its response never reached the client.
                assert "--immutable" in cmd
                raise subprocess.CalledProcessError(5, cmd)
            data = b""
        elif cmd[1:3] == ["lsjson", "--recursive"]:
            prefix = key + "/" if key else ""
            data = json.dumps([
                {"Path": path.removeprefix(prefix)} for path in files if path.startswith(prefix)
            ]).encode()
        elif key not in files:
            raise subprocess.CalledProcessError(3, cmd)
        elif cmd[1:3] == ["lsjson", "--stat"]:
            data = b'{"IsDir":false}'
        else:
            assert cmd[1] == "cat"
            data = files[key]
            if "--count" in cmd:
                data = data[:int(cmd[cmd.index("--count") + 1])]
        return subprocess.CompletedProcess(cmd, 0, data)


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
        self.settings = dict(unmetered_only=True, series=["mini", "daily"],
                             history_start=dict(mini="2025-01-01", daily="2025-01-01"))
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
            market_requests=dict(inbox="requests-uid", outbox="receipts-uid", new_history=True,
                           feedback=True, enabled=True, default_priority=1, default_ttl_days=1),
        )

    def tick(self, *, expected_state="checked"):
        endpoints = {"market-in": self.inbox, "market-out": self.outbox}

        class Replica(snap.RcloneScopedDriveTransport):
            def __new__(cls, name, *args, **kwargs):
                return endpoints[name]

        self.inputs.refresh()
        write(self.work / "backfill.json", self.inputs.health.read_bytes())
        with patch.object(snap, "RcloneScopedDriveTransport", Replica):
            status = owner.tick(self.root, self.spec, self.inputs.publisher, self.cutoff,
                                {"databento": self.policy}.__getitem__)
        self.assertEqual(status["state"], expected_state)
        self.assertFalse(Volume(self.inputs.base / "holdout").list_files())
        return status

    def deliver(self):
        with patch.object(stock.stock, "CLOSE", time_ns() - 3 * stock.storage.DAY):
            self.inputs.ingest("mini")

    def send_feedback(self, number):
        clear = dict(status="clear", observation="Checked coverage", impact="", follow_up="")
        record(self.ws.root, dict(
            schema="research-feedback.v1", kind="descriptive", study="idea", round=number,
            failure_count=0, feedback=dict(framework=clear, data=clear)
        ), outgoing=self.inbox)

    def configure_roster(self, text, *, official=True, live=False):
        self.private.parent.chmod(0o700)
        host = Config(self.root)
        cfg = dict(
            policy.DEFAULT, key="a" * 64, password="offline-only" * 2,
            primary="offline-primary", backup="offline-backup", research_snapshot=True,
            research_dev="offline-development", research_holdout="offline-holdout",
            market_requests_enabled=True, market_requests_new_history=True,
            market_requests_in=self.spec["market_requests"]["inbox"], market_requests_out=self.spec["market_requests"]["outbox"],
            databento=True, databento_license=self.policy.license_id, eq_archive=True,
            eq_daily=True, eq_unmetered=True, eq_cross_device=True,
            eq_start="2025-01-01", eq_mini=True, eq_live=live,
            eq_official=official, eq_definitions="" if official else text,
        )
        write(host.production, policy.validate(cfg))
        if official:
            grant = policy.encode(dict(
                schema="listing-grant.v1", license=self.policy.license_id, official_pair=True,
                definitions=True, extend_scope=True, evidence="offline", expires_ns=time_ns() + stock.storage.DAY,
            ))
            write(host.directory / "universe-policy.json", grant)
            directory = self.root / "data/universe"
            generation = sha256(b"manifest:" + text.encode()).hexdigest()
            roster = directory / "listings" / generation / "definitions.csv"
            roster.parent.mkdir(mode=0o700, parents=True)
            directory.chmod(0o700)
            write(roster, text.encode())
            write(directory / "head.json", policy.encode(dict(
                generation=generation, binding=sha256(grant).hexdigest(),
                license=self.policy.license_id, sha256=sha256(text.encode()).hexdigest(),
            )))
        market.materialize(cfg, self.private, host.databento, policy.save)

    def catalog(self):
        return owner.preparer(
            self.private, self.work, self.inputs.sources, self.inputs.publisher,
            self.cutoff, {"databento":self.policy}, True,
        ).catalog

    def test_official_only_large_roster_limits_revision_scan_to_one_symbol(self):
        manual = self.private / "definitions.csv"
        text = read(manual).decode()
        manual.unlink()
        text += "".join(
            f"TEST{i},XNYS,etf,2025-01-01,,{stock.stock.SESSION.opens},d1\n" for i in range(7000)
        )
        self.configure_roster(text, live=True)
        self.assertGreater((self.private / "equities.json").stat().st_size, 65536)
        self.assertFalse(manual.exists())
        ticket = self.desk.ensure("official", **stock.line())["ticket"]
        with patch.object(owner, "visible_definitions", wraps=market.visible_definitions) as visible:
            self.assertEqual(self.tick()["pending"], 1)
        self.assertEqual([len(call.args[0]) for call in visible.call_args_list], [1])
        self.assertEqual(len(self.inputs.interests()), 1)
        self.deliver()
        self.assertEqual(self.tick()["ready"], 1)
        self.assertEqual(self.desk.resume(ticket)["rows"], 210)

    def test_official_switch_never_falls_back_to_previous_or_manual_roster(self):
        manual = self.private / "definitions.csv"
        self.configure_roster(read(manual).decode())
        self.catalog()
        settings = self.private / "equities.json"
        previous = read(settings)
        self.configure_roster(f"SECOND,XNAS,stock,2025-01-01,,{stock.stock.SESSION.opens},d1\n")
        active = read(settings)
        write(settings, previous)
        with self.assertRaises(Refused):
            self.catalog()
        write(settings, active)
        self.assertIn(b"EXAMPLE", read(manual))
        ticket = self.desk.ensure("removed", **stock.line())["ticket"]
        self.assertEqual(self.tick()["blocked"], 1)
        self.assertEqual(self.desk.resume(ticket)["code"], "unlisted")
        self.assertFalse(self.inputs.interests())

    def test_stale_collector_cannot_restore_a_narrowed_host_grant(self):
        self.configure_roster(read(self.private / "definitions.csv").decode())
        path = self.private.parent / "production.json"
        initial = decode(read(path))
        for update in (
            dict(market_requests_enabled=False, market_requests_new_history=False),
            dict(market_requests_new_history=False),
            dict(eq_start="2025-07-07"),
            dict(eq_mini=False),
            dict(eq_mini_start="2025-07-07"),
            dict(eq_daily_start="2025-07-07"),
            dict(eq_mini_mode="off", eq_mini=False),
        ):
            with self.subTest(update=update):
                edited = dict(initial, **update)
                if "eq_start" in update or update == {"eq_mini": False}:
                    # Recreate the pre-split host configuration. Current per-feed
                    # fields otherwise take precedence over the legacy mirrors.
                    for field in ("eq_mini_start", "eq_daily_start", "eq_mini_mode"):
                        edited.pop(field)
                write(path, policy.validate(edited))
                with self.assertRaisesRegex(Refused, "market_grant"):
                    self.catalog()

    def test_option_request_scope_intersects_host_tier_and_collector(self):
        import test_option_requests as theta
        from fertile_finance.core.object_ref import LicensePolicy

        case = theta.ThetaRequest()
        self.addCleanup(case.doCleanups)
        case.setUp()
        grant = LicensePolicy(case.cfg.license, True, False, False, True)
        grants = {"thetadata": grant}
        original = case.cfg

        def load(tier, settings):
            if tier is not None:
                path = self.private.parent / "production.json"
                write(path, policy.validate(dict(
                    decode(read(path)), theta=tier, archive_theta=True,
                    theta_cross_device=True, theta_license=grant.license_id,
                )))
            case.sources.options = settings
            case.catalog = owner.preparer(
                self.private, self.work, case.sources, self.inputs.publisher,
                self.cutoff, grants, True,
            ).catalog

        # A standalone collector is still governed by its own settings.
        load(None, original)
        case.binding("option_greeks_second_order")
        self.configure_roster(read(self.private / "definitions.csv").decode())
        for tier, expected in (("pro", (True, True, True)), ("value", (False, False, False)),
                               ("standard", (True, True, False)), ("pro", (True, True, True))):
            load(tier, original)
            for product in ("option_chain", "option_oi"):
                case.binding(product)
            for product, allowed in zip(
                ("option_trade_quote", "option_greeks", "option_greeks_second_order"),
                expected, strict=True,
            ):
                with self.subTest(tier=tier, product=product):
                    if allowed:
                        case.binding(product)
                    else:
                        with self.assertRaises(Blocked):
                            case.binding(product)
        # A production change never grants a feed disabled on the collector.
        low = replace(original, daily_greeks=False, minutes=False, trade_quotes=False)
        load("pro", low)
        case.binding("option_chain")
        for stream in ("option_greeks", "option_greeks_second_order", "option_trade_quote"):
            with self.assertRaises(Blocked):
                case.binding(stream)
        self.assertEqual(case.sources.options, low)

    def test_equity_fixed_end_caps_new_backfill_without_hiding_available_history(self):
        self.configure_roster(read(self.private / "definitions.csv").decode())
        path = self.private.parent / "production.json"
        initial = decode(read(path))
        settings = self.private / "equities.json"
        collector = decode(read(settings))

        def operations(freq):
            part, = stock.requirements([stock.line(freq)])
            now = time_ns()
            binding = self.catalog().resolve(
                part, stock.Rule(), as_of_ns=now, now_ns=now, data_only=True
            )
            return binding.access.operations

        for alias, freq, other in (("mini", "1m", "1d"), ("daily", "1d", "1m")):
            with self.subTest(alias=alias):
                write(settings, policy.encode(collector))
                for end, allowed in (("2025-07-03", True), ("2025-07-02", False)):
                    edited = dict(initial, **{
                        f"eq_{alias}_end_mode": "fixed", f"eq_{alias}_end": end,
                    })
                    write(path, policy.validate(edited))
                    self.assertEqual("backfill" in operations(freq), allowed)
                    self.assertIn("history", operations(freq))
                    self.assertIn("backfill", operations(other))
                write(path, policy.validate(initial))
                write(settings, policy.encode(dict(
                    collector, history_end={alias: "2025-07-02"}, history_end_mode={alias: "fixed"}
                )))
                self.assertNotIn("backfill", operations(freq))
                self.assertIn("backfill", operations(other))
                write(settings, policy.encode(dict(collector, history_end_mode={alias: "fixed"})))
                with self.assertRaisesRegex(Refused, "market_grant"):
                    self.catalog()

    def test_current_option_history_limit_applies_to_stale_collector(self):
        import test_option_requests as theta
        from fertile_finance.core.object_ref import LicensePolicy
        from fertile_finance.data_layer.market_requirements import Rule, requirements

        case = theta.ThetaRequest()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.configure_roster(read(self.private / "definitions.csv").decode())
        path = self.private.parent / "production.json"
        write(path, policy.validate(dict(
            decode(read(path)), theta="value", archive_theta=True,
            theta_cross_device=True, theta_license=case.cfg.license,
        )))
        grant = LicensePolicy(case.cfg.license, True, False, False, True)
        def resolve(start, day):
            case.sources.options = replace(case.cfg, history_start=start)
            desk = owner.preparer(self.private, self.work, case.sources, self.inputs.publisher,
                                  self.cutoff, {"thetadata": grant}, True)
            part, = requirements([dict(
                instrument_id="option:TEMP:OPRA", dataset="option_chain", frequency="1d",
                start_date=day, end_date=day,
            )], strict=True)
            return desk.catalog.resolve(part, Rule(), as_of_ns=case.now, now_ns=case.now, data_only=True)

        with self.assertRaises(Blocked):
            resolve("2016-01-01", "2019-12-31")
        resolve("2016-01-01", "2020-01-02")
        with self.assertRaises(Blocked):
            resolve("2025-11-01", "2020-01-02")
        # An in-flight collector may still offer a product that the host just
        # disabled or narrowed, even without a change of subscription tier.
        path = self.private.parent / "production.json"
        current = decode(read(path))
        for overrides in (
            {"enabled": False},
            {"enabled": True, "history_start": "2020-01-03"},
            {"enabled": True, "history_end": "2020-01-02"},
        ):
            with self.subTest(overrides=overrides):
                write(path, policy.validate(dict(current, theta_items={"chain": overrides})))
                if "history_end" in overrides:
                    resolve("2016-01-01", "2020-01-02")
                with self.assertRaises(Blocked):
                    resolve("2016-01-01", "2020-01-03" if "history_end" in overrides else "2020-01-02")

    def test_snapshot_ignores_retired_switches_but_rejects_revoked_license(self):
        self.configure_roster(read(self.private / "definitions.csv").decode())
        path = self.private.parent / "production.json"
        cross_device_only = read(path)
        write(path, policy.validate(dict(decode(cross_device_only), eq_hosted_colab=True)))
        self.catalog()
        self.policy = replace(self.policy, hosted_colab=True)
        self.catalog()
        write(path, cross_device_only)
        self.catalog()
        legacy = decode(cross_device_only)
        legacy["eq_cross_device"] = False
        write(path, policy.validate(legacy))
        self.catalog()
        del legacy["eq_cross_device"], legacy["eq_hosted_colab"]
        write(path, policy.encode(legacy))
        self.catalog()
        write(path, policy.validate(dict(legacy, databento_license="changed-provider-license")))
        with self.assertRaisesRegex(Refused, "market_grant"):
            self.catalog()

    def test_official_requires_current_grant_generation_and_contents(self):
        manual = self.private / "definitions.csv"
        self.configure_roster(read(manual).decode())
        settings = self.private / "equities.json"
        active = decode(read(settings))
        for target in (str(manual), str(self.root / "other.csv"), None):
            with self.subTest(target=target):
                stale = dict(active, definitions=target)
                if target is None:
                    stale.pop("definitions")
                write(settings, policy.encode(stale))
                with self.assertRaises(Refused):
                    self.catalog()
        write(settings, policy.encode(active))
        roster = Path(active["definitions"])
        write(roster, read(manual).replace(b"EXAMPLE", b"OTHER"))
        with self.assertRaises(Refused):
            self.catalog()
        write(roster, read(manual))
        grant = self.private.parent / "universe-policy.json"
        head = self.root / "data/universe/head.json"
        expired = policy.encode(dict(decode(read(grant)), expires_ns=1))
        write(grant, expired)
        write(head, policy.encode(dict(decode(read(head)), binding=sha256(expired).hexdigest())))
        with self.assertRaises(Refused):
            self.catalog()
        self.assertFalse(self.inputs.interests())

    def test_revision_precedes_venue_kind_day_and_version_checks(self):
        initial = read(self.private / "definitions.csv").decode()
        t = self.cutoff
        self.configure_roster(initial + (
            f"EXAMPLE,XNAS,etf,2025-01-01,,{t + 1},d1\n"
            f"EXAMPLE,XNYS,stock,2025-01-01,,{t + 2},d1\n"
            f"EXAMPLE,XNYS,etf,2025-01-01,2025-07-02,{t + 3},d1\n"
            f"EXAMPLE,XNYS,etf,2025-07-03,,{t + 4},d2\n"
            f"EXAMPLE,XNYS,etf,2025-07-03,,{t + 5},d1\n"
            f"EXAMPLE,XNAS,etf,2025-01-01,2025-07-02,{t + 6},d3\n"
        ))
        catalog = self.catalog()
        part, = stock.requirements([stock.line()])

        def resolve(when):
            return catalog.resolve(part, stock.Rule(), as_of_ns=when, now_ns=time_ns(), data_only=True)

        self.assertEqual(resolve(t).definition, "d1")
        for when in (t + 1, t + 2, t + 3):
            with self.subTest(when=when), self.assertRaisesRegex(Blocked, "unlisted"):
                resolve(when)
        with self.assertRaisesRegex(Blocked, "permission"):
            resolve(t + 4)
        self.assertEqual(resolve(t + 6).definition, "d1")
        self.assertEqual(resolve(t).definition, "d1")

    def test_explicit_manual_roster_rejects_other_files(self):
        manual = self.private / "definitions.csv"
        self.configure_roster(read(manual).decode(), official=False)
        self.catalog()
        settings = self.private / "equities.json"
        other = self.root / "other.csv"
        write(other, read(manual))
        write(manual, read(other).replace(b"EXAMPLE", b"OTHER"))
        with self.assertRaises(Refused):
            self.catalog()
        write(manual, read(other))
        write(settings, policy.encode(dict(decode(read(settings)), definitions=str(other))))
        with self.assertRaises(Refused):
            self.catalog()

    def test_web_cancel_releases_only_pending_ticket_after_restart(self):
        ticket = self.desk.ensure("stop", **stock.line())["ticket"]
        self.assertEqual(self.tick()["pending"], 1)
        projection = owner.summary(self.work)
        task, = projection["tasks"]
        self.assertEqual(task["request"], ticket)
        self.assertEqual(task["datasets"][0]["source"], "databento")
        self.assertFalse({"provenance", "output"} & task["datasets"][0].keys())
        with self.assertRaises(Refused):
            owner.cancel(self.work, "../secrets")
        with self.assertRaises(Refused):
            owner.cancel(self.work, "f" * 64)
        self.assertTrue(self.inputs.interests())
        owner.cancel(self.work, ticket)
        self.assertTrue(owner.summary(self.work)["tasks"][0]["cancelling"])
        self.assertEqual(self.tick()["blocked"], 1)
        self.assertEqual(self.desk.resume(ticket)["code"], "cancelled")
        self.assertFalse(self.inputs.interests())
        self.assertEqual(self.tick()["pending"], 0)
        with self.assertRaises(Refused):
            owner.cancel(self.work, ticket)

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
        self.send_feedback(1)
        self.assertEqual(self.tick()["imported"], 1)
        self.assertEqual(self.tick()["imported"], 0)
        view = dispatch(self.lab, "feedback", {})
        self.assertEqual(view["rounds"], 1)
        self.assertEqual(view["transfers"][0]["state"], "ready")
        self.assertNotIn("EXAMPLE", json.dumps(view))

        # A later routine export can include a different listing, but must
        # never export the reserved MINI partition again, even after opt-out.
        self.inputs.ingest("mini", "SECOND")
        published = []
        publish_minutes(self.private, self.inputs.base, self.inputs.base / "publisher",
                        self.policy, time_ns(), "synthetic", lambda *args, **kw: published.append(args))
        self.assertEqual(len(published), 1)

    def test_unmounted_lab_retries_only_terminal_progress_on_the_original_route(self):
        ticket = self.desk.ensure("offline", **stock.line())["ticket"]
        self.assertEqual(self.tick()["pending"], 1)
        self.send_feedback(1)
        saved = self.lab.rename(self.root / "detached")
        self.deliver()
        result = self.tick()
        self.assertEqual((result["ready"], result["projection_failed"], result["imported"]), (1, 1, 0))
        self.assertEqual(self.desk.resume(ticket)["rows"], 210)
        self.assertFalse(self.lab.exists())
        self.assertEqual(dispatch(saved, "feedback", {})["transfers"][0]["state"], "pending")

        # Reading another lab, or disabling feedback during recovery, cannot
        # consume the marker. A published receipt must never be produced again.
        config = self.root / "config/runtime.env"
        settings = read(config)
        other = Volume(self.root / "other-lab").root
        with (patch.object(self.outbox, "put_bytes", side_effect=AssertionError()),
              patch("fertile_finance.runtime.research.market_requests.advance", side_effect=AssertionError())):
            write(config, settings.replace(str(self.lab).encode(), str(other).encode()))
            self.assertEqual(self.tick()["ready"], 0)
            self.assertEqual(dispatch(other, "feedback", {})["transfer_count"], 0)
            write(config, settings)
            saved.rename(self.lab)
            self.spec["market_requests"]["feedback"] = False
            self.assertEqual(self.tick()["ready"], 0)
            self.assertEqual(dispatch(self.lab, "feedback", {})["transfers"][0]["state"], "pending")
            self.spec["market_requests"]["feedback"] = True
            self.assertEqual(self.tick()["imported"], 1)
            transfer, = dispatch(self.lab, "feedback", {})["transfers"]
            self.assertEqual((transfer["request"], transfer["state"], transfer["verified"]),
                             (ticket, "ready", 1))
            with patch("fertile_finance.runtime.unified.feedback.transfer") as replay:
                self.assertEqual(self.tick()["ready"], 0)
                replay.assert_not_called()

    def test_feedback_needs_both_grants_while_market_requests_continue(self):
        self.configure_roster(read(self.private / "definitions.csv").decode(), official=False)
        path = self.private.parent / "production.json"
        cfg = decode(read(path))
        self.assertFalse(cfg["market_requests_feedback"])
        self.send_feedback(1)
        ticket = self.desk.ensure("independent", **stock.line())["ticket"]
        with patch.object(owner, "lab_root", wraps=owner.lab_root) as lab:
            # Stale snapshot still allows feedback, but the current host does not.
            status = self.tick()
            self.assertEqual((status["pending"], status["imported"]), (1, 0))
            self.deliver()
            # The snapshot has not yet incorporated the new feedback grant.
            write(path, policy.validate(dict(cfg, market_requests_feedback=True)))
            self.spec["market_requests"]["feedback"] = False
            status = self.tick()
            self.assertEqual((status["ready"], status["imported"]), (1, 0))
            lab.assert_not_called()
        self.assertFalse(list(self.lab.iterdir()))
        self.assertEqual(self.desk.resume(ticket)["rows"], 210)
        self.spec["market_requests"]["feedback"] = True
        self.assertEqual(self.tick()["imported"], 1)
        self.assertEqual(self.tick()["imported"], 0)

    def test_feedback_only_rechecks_current_permission_after_revocation(self):
        self.configure_roster(read(self.private / "definitions.csv").decode(), official=False)
        path = self.private.parent / "production.json"
        cfg = dict(decode(read(path)), market_requests_enabled=False, market_requests_new_history=False,
                   market_requests_feedback=True)
        write(path, policy.validate(cfg))
        self.send_feedback(1)
        with patch.object(owner, "preparer", wraps=owner.preparer) as prepare:
            self.assertEqual(self.tick()["imported"], 1)
            prepare.assert_not_called()
        self.spec["market_requests"].update(enabled=False, new_history=False)
        self.send_feedback(2)
        write(path, policy.validate(dict(cfg, market_requests_feedback=False)))
        with patch.object(owner, "lab_root", wraps=owner.lab_root) as lab:
            self.assertEqual(self.tick()["imported"], 0)
            lab.assert_not_called()
        self.assertEqual(dispatch(self.lab, "feedback", {})["rounds"], 1)
        write(path, policy.validate(cfg))
        self.assertEqual(self.tick()["imported"], 1)
        self.assertEqual(dispatch(self.lab, "feedback", {})["rounds"], 2)

    def test_stale_exchange_folders_are_rejected_before_access(self):
        self.configure_roster(read(self.private / "definitions.csv").decode(), official=False)
        for key in ("inbox", "outbox"):
            with self.subTest(key=key), patch.object(snap, "RcloneScopedDriveTransport") as remote:
                settings = dict(self.spec["market_requests"], **{key: "old-folder"})
                spec = dict(self.spec, market_requests=settings)
                result = owner.tick(self.root, spec, self.inputs.publisher, self.cutoff,
                                    {"databento": self.policy}.__getitem__)
                self.assertEqual(result["state"], "unavailable")
                remote.assert_not_called()

    def test_stale_history_grant_does_not_starve_authorized_feedback(self):
        self.configure_roster(read(self.private / "definitions.csv").decode(), official=False)
        path = self.private.parent / "production.json"
        cfg = dict(decode(read(path)), market_requests_new_history=False, market_requests_feedback=True)
        write(path, policy.validate(cfg))
        self.send_feedback(1)
        self.desk.ensure("stale-history", **stock.line())
        with patch.object(owner, "preparer", wraps=owner.preparer) as prepare:
            status = self.tick(expected_state="unavailable")
            prepare.assert_called_once()
        self.assertFalse(self.inputs.interests())
        self.assertFalse(self.outbox.list_files())
        self.assertEqual(status["imported"], 1)
        self.assertEqual(dispatch(self.lab, "feedback", {})["rounds"], 1)
        self.spec["market_requests"]["new_history"] = False
        self.assertEqual(self.tick()["imported"], 0)
        self.assertEqual(dispatch(self.lab, "feedback", {})["rounds"], 1)

    def test_scheduled_snapshot_job_uses_regular_writer_without_hosted_compute(self):
        base = self.inputs.base
        profile = self.private / "research-drive.conf"
        write(self.private / "setup-rclone.conf", (
            b"[setup]\ntype = drive\nroot_folder_id = test-folder-only\n"
            b'token = {"access_token":"example","refresh_token":"fake-token"}\n'
        ))
        cfg = dict(
            policy.DEFAULT, key="test", research_snapshot=True,
            research_dev="synthetic-development", research_holdout="synthetic-holdout",
            market_requests_enabled=True, market_requests_feedback=True, market_requests_new_history=True,
            market_requests_in=self.spec["market_requests"]["inbox"], market_requests_out=self.spec["market_requests"]["outbox"],
            databento=True, eq_archive=True, eq_unmetered=True, eq_start="2025-01-01",
            eq_mini=True, eq_cross_device=True,
        )
        write(profile, policy.research_drive_profile(SimpleNamespace(directory=self.private), cfg))
        spec = dict(
            self.spec, rclone_config=str(profile),
            schema="production-research-snapshot.v1",
            dev_remote="research-dev", dev_folder_id=cfg["research_dev"],
            holdout_remote="research-holdout", holdout_folder_id=cfg["research_holdout"],
            state_dir=str(base / "publisher"), dev_cutoff_ns=self.cutoff,
            sources=dict(databento=dict(
                license_id="synthetic", cross_device=True, hosted_colab=False,
                derive_allowed=True, display_allowed=False, expires_at_ns=str(4102444800 * 10**9),
            )),
        )
        write(self.private / "research-snapshot.json", owner.encode(spec))
        # The requester has distinct local aliases and no holdout section.
        client = self.ws.root / "client.conf"
        folders = dict(submit=cfg["market_requests_in"], results=cfg["market_requests_out"], data=cfg["research_dev"])
        write(client, "".join(
            f"[{name}]\ntype = drive\nroot_folder_id = {folder}\nscope = "
            + ("drive.file" if name == "submit" else "drive.readonly") + "\n"
            for name, folder in folders.items()
        ).encode())

        def desk():
            def remote(name):
                return snap.RcloneScopedDriveTransport(name, folders[name], rclone_config=client)
            return Workspace(self.ws.root).data_requests(
                inbox=remote("submit"), outbox=remote("results"), development=remote("data")
            )

        drive = OfflineDrive()
        self.inputs.refresh()
        write(self.work / "backfill.json", self.inputs.health.read_bytes())
        with patch.object(snap.subprocess, "run", drive.run):
            interrupted = desk().ensure("scheduled", **stock.line())
            self.assertEqual(interrupted["code"], "offline")
            ticket = interrupted["ticket"]
            self.assertEqual(desk().resume(ticket)["code"], "submitted")
            research_snapshot(self.root)
            self.assertEqual(owner.summary(self.work)["pending"], 1)
            self.assertEqual(len(self.inputs.interests()), 1)
            self.assertEqual(desk().resume(ticket)["code"], "missing")
            # Unequal windows reveal an off-by-one error that constant volumes cannot.
            minute = stock.stock.minute
            with patch.object(stock.stock, "minute", side_effect=lambda n: minute(n, n + 1)):
                self.deliver()
            research_snapshot(self.root)
            self.assertEqual(owner.summary(self.work)["ready"], 1)
            result = desk().resume(ticket)
            self.assertEqual((result["state"], result["rows"]), ("ready", 210))
            self.assertEqual(result["usage"], "observations_only")
            self.assertIsNone(result["late_for_next_open"])
            self.assertEqual(result["received_after_event"], 210)
            bars = self.ws.query(Source(**result["source"])).rows()
            volume = [Decimal(row["volume_qty"]) for row in bars]
            self.assertEqual(volume, list(range(1, 211)))
            self.assertEqual((sum(volume[:30]), sum(volume[-30:])), (465, 5865))
            research_snapshot(self.root)
            self.assertFalse(drive.files.get(cfg["research_holdout"]))
            self.assertEqual(sum(name == "submit" for name, _ in drive.writes), 1)
            self.assertFalse(self.inputs.interests())
            self.assertEqual(len(self.ws.datasets()), 1)
            self.assertEqual(desk().resume(ticket), result)
            self.assertFalse((self.lab / "binding.json").exists())
            transfer, = dispatch(self.lab, "feedback", {})["transfers"]
            self.assertEqual(transfer["request"], ticket)
            self.assertNotIn("EXAMPLE", json.dumps(transfer))
            if hasattr(Evaluation, "holding_bars"):
                self.assertEqual(transfer["frequency"], "1m")
                self.assertEqual(transfer["source_coverage"], [
                    dict(source="databento", required=1, verified=1, state="ready", code="verified")
                ])

    def test_out_of_scope_never_prioritizes_the_collector(self):
        settings = dict(self.settings, history_start=dict(mini="2025-07-07"))
        write(self.private / "equities.json", owner.encode(settings))
        ticket = self.desk.ensure("late", **stock.line())["ticket"]
        self.assertEqual(self.tick()["blocked"], 1)
        self.assertEqual(self.desk.resume(ticket)["code"], "permission")
        self.assertFalse(self.inputs.interests())

    def test_unsafe_feedback_directory_does_not_interrupt_the_data_job(self):
        external = self.root / "data-store"
        ledger = Volume(external / "private-subaccounts").root
        write(self.root / "config/runtime.env", (
            f"FERTILE_DATA_ROOT={external}\nFERTILE_LAB_ROOT={ledger}\n"
            "WEB_STRATEGY_LAB_PYTHON=/opt/isolated/bin/python\n"
        ).encode())
        ticket = self.desk.ensure("separate", **stock.line())["ticket"]
        status = self.tick()
        self.assertEqual((status["projection_failed"], status["pending"]), (1, 1))
        self.assertEqual(self.desk.resume(ticket)["code"], "missing")
        self.assertFalse(list(ledger.iterdir()))


if __name__ == "__main__":
    unittest.main()
