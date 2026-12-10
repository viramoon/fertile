"""Offline safety checks. Never contact IB or start the broker's application."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
MODULE = REPO / "scripts/ibgateway.py"
spec = importlib.util.spec_from_file_location("gateway", MODULE)
gw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gw)


class Gateway(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.root = root
        for name, path in {
            "ROOT": root, "RUN": root / "run", "LOG": root / "logs", "DATA": root / "data",
            "INI": root / "run/config.ini", "STATE": root / "run/state.json",
            "POLICY": root / "tools/ibgateway/loopback.so",
        }.items():
            guard = patch.object(gw, name, path)
            guard.start()
            self.addCleanup(guard.stop)
        for path in (gw.RUN, gw.LOG, gw.DATA):
            path.mkdir(mode=0o700)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("IB_", "IBKR_"))}
        self.env["FERTILE_ROOT"] = str(root)

    def secret(self, mode=None, account=None, *, legacy=False, extra=""):
        path = self.root / "secrets" / ("ibkr-paper.env" if legacy else "ibkr.env")
        path.parent.mkdir(exist_ok=True)
        settings = {"IBKR_USERNAME": "fixture-login", "IBKR_PASSWORD": "fixture-password"}
        if mode is not None:
            settings["IB_ACCOUNT_MODE"] = mode
        if account is not None:
            settings["IB_ALLOWED_ACCOUNT"] = account
        path.write_text("".join(f"{key}={value}\n" for key, value in settings.items()) + extra)
        path.chmod(0o600)
        return path

    def command(self, command, **overrides):
        return subprocess.run([REPO / "scripts/ibgateway.sh", command],
                              env={**self.env, **overrides}, capture_output=True, text=True, check=False)

    def assert_failure(self, result, code, *values):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertTrue(result.stdout, result.stderr)
        self.assertEqual(json.loads(result.stdout)["state"], code)
        output = result.stdout + result.stderr
        for value in ("fixture-login", "fixture-password", *values):
            self.assertNotIn(value, output)

    def write_executable(self, path, body, *, shebang="#!/bin/sh"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{shebang}\n{body}")
        path.chmod(0o700)

    def test_real_missing_credentials_guard(self):
        for command in ("run", "status", "xvfb", "check"):
            p = subprocess.run([REPO / "scripts/ibgateway.sh", command],
                               env=self.env, capture_output=True, check=False)
            self.assertEqual(p.returncode, 1)
            self.assertEqual(json.loads(p.stdout)["state"], "needs_credentials")
        saved = json.loads((self.root / "run/ibgateway/state.json").read_text())
        self.assertEqual(saved["attempts"], 0)
        self.assertFalse((self.root / "run/ibgateway/config.ini").exists())

    def test_private_configuration_preserves_jts_and_literal_values(self):
        secret = self.root / "secrets/ibkr-paper.env"
        secret.parent.mkdir()
        secret.write_text("IBKR_USERNAME=test\nIBKR_PASSWORD=example:=\\ 保\n")
        secret.chmod(0o644)
        with self.assertRaisesRegex(gw.GatewayError, "invalid_credentials_permissions"):
            gw.configuration(read=True)
        secret.chmod(0o600)
        (gw.DATA / "jts.ini").write_text("[Other]\nKeep=yes\n")
        gw.configure(gw.configuration(read=True))
        self.assertEqual(gw.INI.stat().st_mode & 0o777, 0o600)
        config = gw.INI.read_text()
        self.assertIn("IbPassword=" + gw.property_value("example:=\\ 保"), config)
        self.assertIn("TradingMode=paper\nReadOnlyApi=yes\nOverrideTwsApiPort=4002", config)
        self.assertIn("Keep=yes", (gw.DATA / "jts.ini").read_text())
        secret.unlink()
        secret.symlink_to(gw.INI)
        with self.assertRaisesRegex(gw.GatewayError, "invalid_credentials_permissions"):
            gw.configuration(read=True)

    def test_status_accepts_credentials_under_effective_root(self):
        secret = self.root / "secrets/ibkr-paper.env"
        secret.parent.mkdir()
        secret.touch(mode=0o600)  # status checks metadata without reading credentials.
        result = subprocess.run([REPO / "scripts/ibgateway.sh", "status"],
                                env=self.env, capture_output=True, check=True)
        self.assertEqual(json.loads(result.stdout), {"state": "stopped", "attempts": 0})

    def test_configuration_rejects_mismatched_mode_account_and_port_before_launch(self):
        live = "U" + "10203040"
        paper = "DU" + "10203040"
        cases = (
            ("fixture-invalid-mode", live, {}, "invalid_account_mode"),
            ("live", None, {}, "missing_allowed_account"),
            ("live", paper, {}, "invalid_allowed_account"),
            ("live", "Uinvalid", {}, "invalid_allowed_account"),
            ("paper", live, {}, "invalid_allowed_account"),
            ("paper", paper, {"IB_GATEWAY_ADDRESS": "127.0.0.1:4001"}, "invalid_gateway_port"),
            ("live", live, {"IB_GATEWAY_ADDRESS": "127.0.0.1:4002"}, "invalid_gateway_port"),
            ("live", live, {"IB_GATEWAY_ADDRESS": "192.0.2.1:4001"}, "invalid_gateway_address"),
            ("live", live, {"IB_GATEWAY_AUTO_RESTART_TIME": "fixture-invalid-time"}, "invalid_restart_time"),
        )
        for mode, account, env, code in cases:
            with self.subTest(mode=mode, code=code):
                self.secret(mode, account)
                result = self.command("run", **env)
                self.assert_failure(result, code, live, paper, "fixture-invalid-mode", "fixture-invalid-time")
                event = (self.root / "logs/ibgateway/events.jsonl").read_text()
                for value in (live, paper, "fixture-login", "fixture-password"):
                    self.assertNotIn(value, event)
                self.assertFalse((self.root / "run/ibgateway/config.ini").exists())

    def test_unified_secret_requires_private_regular_file_without_legacy_fallback(self):
        self.secret(legacy=True)
        live = "U" + "10203040"
        path = self.secret("live", live)
        path.chmod(0o640)
        self.assert_failure(self.command("run"), "invalid_credentials_permissions", live)
        path.unlink()
        path.symlink_to(path.with_name("ibkr-paper.env"))
        self.assert_failure(self.command("run"), "invalid_credentials_permissions", live)
        path.unlink()
        self.secret("live", live)
        other_uid = os.getuid() + 1
        with patch.object(os, "getuid", return_value=other_uid):
            with self.assertRaisesRegex(gw.GatewayError, "^invalid_credentials_permissions$"):
                gw.configuration()
        for extra in ("IB_ACCOUNT_MODE=live\n", "ReadOnlyApi=no\n", "AllowOrders=yes\n"):
            with self.subTest(extra=extra):
                self.secret("paper", extra=extra)
                self.assert_failure(self.command("run"), "invalid_credentials_file", live)

    def test_config_enforces_only_readonly_api_in_both_modes(self):
        for mode, port, account, session in (
            ("paper", 4002, None, "secondary"),
            ("live", 4001, "U" + "10203040", "secondary"),
        ):
            with self.subTest(mode=mode):
                self.secret(mode, account)
                config = gw.configuration(read=True)
                with patch.dict(os.environ, {"ReadOnlyApi": "no", "IBKR_PASSWORD": "ambient-ignored"}):
                    gw.configure(config)
                lines = gw.INI.read_text().splitlines()
                self.assertIn(f"TradingMode={mode}", lines)
                self.assertIn(f"OverrideTwsApiPort={port}", lines)
                self.assertIn(f"ExistingSessionDetectedAction={session}", lines)
                self.assertEqual([line for line in lines if line.startswith("ReadOnlyApi=")], ["ReadOnlyApi=yes"])
                self.assertIn("ReloginAfterSecondFactorAuthenticationTimeout=no", lines)
                self.assertIn("ExitAfterSecondFactorAuthenticationTimeout=yes", lines)
                self.assertIn("IbPassword=" + gw.property_value("fixture-password"), lines)
                gw.verify_readonly(config)
                original = gw.INI.read_text()
                for corrupted in (
                    original.replace("ReadOnlyApi=yes", "ReadOnlyApi=no"),
                    original.replace("ReadOnlyApi=yes\n", ""),
                    original + "ReadOnlyApi=no\n",
                    original + "ReadOnlyApi=yes\n",
                    original + r"ReadOnly\u0041pi=no" + "\n",
                ):
                    gw.INI.write_text(corrupted)
                    with self.assertRaisesRegex(gw.GatewayError, "^invalid_readonly_api$"):
                        gw.verify_readonly(config)

    def test_generated_gateway_restart_time(self):
        self.secret("live", "U" + "10203040")
        for text, expected in (("00:03", "12:03 AM"), ("12:00", "12:00 PM"), ("23:17", "11:17 PM")):
            with self.subTest(text=text), patch.dict(os.environ, {"IB_GATEWAY_AUTO_RESTART_TIME": text}):
                gw.configure(gw.configuration(read=True))
                self.assertIn(f"AutoRestartTime={expected}\n", gw.INI.read_text())

    def test_production_gateway_has_no_order_switch(self):
        paths = [REPO / f"scripts/{name}" for name in (
            "ibgateway.py", "ibgateway.sh", "ibgateway-java", "ibkr_config.py", "ib-check.sh", "install-ibgateway.sh",
        )]
        paths += [REPO / "deploy/ibkr.env.example", *sorted((REPO / "deploy/ibgateway").glob("*"))]
        for path in paths:
            with self.subTest(path=path.relative_to(REPO)):
                content = path.read_text()
                self.assertNotRegex(content, r"(?i)ReadOnlyApi[\"']?\s*[:=]\s*[\"']?(?:no|false|0)\b")
                self.assertNotRegex(content, r"(?i)\b(?:Allow|Enable)[_-]?(?:Api[_-]?)?(?:Order|OrderEntry|Trading)s?\b")
                self.assertNotRegex(content, r"(?i)\b(?:place|modify|cancel)[_-]?orders?\b")

    def test_kernel_loopback_policy_and_scope(self):
        gw.POLICY.parent.mkdir(parents=True)
        subprocess.run(["cc", "-Wall", "-Wextra", "-Werror", "-shared", "-fPIC",
                        REPO / "deploy/ibgateway/loopback.c", "-ldl", "-o", gw.POLICY], check=True)
        env = dict(self.env, LD_PRELOAD=str(gw.POLICY))
        subprocess.run([sys.executable, MODULE, "--verify-bind"], env=env, check=True)
        snippet = """import socket
s=socket.socket()
s.bind(('0.0.0.0', 4002))
s.listen()
print(s.getsockname()[0], flush=True)
input()
"""
        for environment, expected in ((env, "127.0.0.1"), (self.env, "0.0.0.0")):
            with subprocess.Popen([sys.executable, "-c", snippet], env=environment, text=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as p:
                try:
                    self.assertEqual(p.stdout.readline().strip(), expected)
                    if expected == "127.0.0.1":
                        self.assertTrue(gw.listeners())
                    else:
                        with self.assertRaisesRegex(gw.GatewayError, "unsafe_listener"):
                            gw.listeners()
                finally:
                    p.communicate("\n")
        # A missing preload library must fail the same preflight instead of starting IBC.
        missing = subprocess.run([sys.executable, MODULE, "--verify-bind"], capture_output=True,
                                 env=dict(self.env, LD_PRELOAD=str(gw.POLICY) + ".missing"))
        self.assertNotEqual(missing.returncode, 0)

    def test_live_kernel_loopback_policy_rejects_wrong_mode_and_dual_stack(self):
        gw.POLICY.parent.mkdir(parents=True)
        subprocess.run(["cc", "-Wall", "-Wextra", "-Werror", "-shared", "-fPIC",
                        REPO / "deploy/ibgateway/loopback.c", "-ldl", "-o", gw.POLICY], check=True)
        env = dict(self.env, LD_PRELOAD=str(gw.POLICY), FERTILE_IB_API_PORT="4001")
        subprocess.run([sys.executable, MODULE, "--verify-bind", "4001"], env=env, check=True)
        snippet = """import socket
s = socket.socket()
s.bind(('0.0.0.0', 4001))
s.listen()
print(s.getsockname()[0], flush=True)
input()
"""
        for environment, expected in ((env, "127.0.0.1"), (self.env, "0.0.0.0")):
            with subprocess.Popen([sys.executable, "-c", snippet], env=environment, text=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as p:
                try:
                    self.assertEqual(p.stdout.readline().strip(), expected)
                    if expected == "127.0.0.1":
                        self.assertTrue(gw.listeners(4001))
                        with self.assertRaisesRegex(gw.GatewayError, "unsafe_listener"):
                            gw.listeners(4002)
                    else:
                        with self.assertRaisesRegex(gw.GatewayError, "unsafe_listener"):
                            gw.listeners(4001)
                finally:
                    p.communicate("\n")

    def probe_fixture(self, *, mode, allowed_account, accounts=None, error=None, server_time=1234):
        port = 4001 if mode == "live" else 4002
        expected = {
            "IB_ACCOUNT_MODE": mode,
            "IB_ALLOWED_ACCOUNT": allowed_account,
            "IB_GATEWAY_ADDRESS": f"127.0.0.1:{port}",
            "IB_LIVE_TEST": "1",
            "IBKR_USERNAME": None,
            "IBKR_PASSWORD": None,
            "IB_PAPER_ACCOUNT_PREFIX": None,
        }
        script = f"""import json, os, sys
assert sys.argv[1:] == ["probe"]
expected = {expected!r}
assert all(os.environ.get(key) == value for key, value in expected.items())
error = {error!r}
if error:
    print(error, file=sys.stderr)
    raise SystemExit(1)
print(json.dumps({{"server_time_unix": {server_time!r}, "managed_accounts": {accounts!r}, "elapsed_ms": 5}}))
"""
        self.write_executable(self.root / "current/bin/finance-ib", script, shebang=f"#!{sys.executable}")

    def prepare_check_config(self):
        run = self.root / "run/ibgateway"
        data = self.root / "data/ibgateway"
        run.mkdir(exist_ok=True)
        data.mkdir(exist_ok=True)
        with patch.object(gw, "INI", run / "config.ini"), patch.object(gw, "DATA", data):
            config = gw.configuration(read=True)
            gw.configure(config)
        (run / "state.json").write_text(json.dumps({"state": "ready", "attempts": 0}))
        if config.mode == "live":
            guard = self.prepare_generation(run)
            (guard / "restart-allowed").write_text("1\n")

    def prepare_generation(self, run):
        guard = run / "java-abcdefgh"
        guard.mkdir()
        (run / "process.json").write_text(json.dumps({"java_guard": guard.name}))
        (guard / "generation").write_text("1\n")
        return guard

    def test_live_check_requires_same_ready_generation_before_and_after_probe(self):
        self.secret("live", "U" + "10203040")
        gw.state("ready")
        guard = self.prepare_generation(gw.RUN)

        def check():
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(gw.main("check"), 1)
            self.assertEqual(json.loads(output.getvalue()), {
                "state": "gateway_restarting", "code": "gateway_restarting",
            })

        with patch.object(gw, "probe") as probe:
            check()
            probe.assert_not_called()

        grant = guard / "restart-allowed"
        grant.write_text("1\n")

        def probe_with_restart(_config):
            (guard / "generation").write_text("2\n")
            grant.write_text("2\n")
            return {"state": "ready"}

        with patch.object(gw, "probe", side_effect=probe_with_restart) as probe:
            check()
            probe.assert_called_once()

    def test_live_probe_transmits_only_connection_settings_and_returns_safe_summary(self):
        live = "U" + "10203040"
        self.secret("live", live)
        self.prepare_check_config()
        self.probe_fixture(mode="live", allowed_account=live, accounts=["U***040"])
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 4001))
            listener.listen()
            result = self.command(
                "check", IB_ACCOUNT_MODE="paper", IB_ALLOWED_ACCOUNT="ambient-ignored",
                IBKR_USERNAME="ambient-user", IBKR_PASSWORD="ambient-pass",
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(summary["state"], "ready")
        self.assertEqual(summary["address"], "127.0.0.1:4001")
        self.assertEqual(summary["server_time_unix"], 1234)
        self.assertEqual(summary["accounts"], 1)
        for value in (live, "fixture-login", "fixture-password", "ambient-user", "ambient-pass"):
            self.assertNotIn(value, result.stdout + result.stderr)

    def test_paper_probe_preserves_legacy_default_and_no_allowlist(self):
        self.secret(legacy=True)
        self.prepare_check_config()
        self.probe_fixture(mode="paper", allowed_account=None, accounts=["DU***120", "DU***"])
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 4002))
            listener.listen()
            result = self.command("check", IB_ALLOWED_ACCOUNT="ambient-ignored")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(summary["state"], "ready")
        self.assertEqual(summary["address"], "127.0.0.1:4002")
        self.assertEqual(summary["account_prefix"], "DU")
        self.assertEqual(summary["accounts"], 2)

    def test_probe_failures_and_invalid_reports_never_disclose_identifiers(self):
        live = "U" + "10203040"
        self.secret("live", live)
        self.prepare_check_config()
        error_suffix = f"{live} fixture-login fixture-password"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 4001))
            listener.listen()
            for diagnostic, code in (
                ("IB_MANAGED_ACCOUNT_REJECTED", "invalid_account_identity"),
                ("IB_API_NOT_READ_ONLY", "invalid_readonly_api"),
                ("developer fixture failure", "probe_failed"),
            ):
                with self.subTest(code=code):
                    self.probe_fixture(
                        mode="live", allowed_account=live, error=f"IBKR probe failed after 5 ms: {diagnostic}: {error_suffix}",
                    )
                    self.assert_failure(self.command("check"), code, live)
            for accounts in ([], ["DU***040"], [live], ["U***341"], ["U***040", "U***341"]):
                with self.subTest(report=accounts):
                    self.probe_fixture(mode="live", allowed_account=live, accounts=accounts)
                    self.assert_failure(self.command("check"), "invalid_account_identity", live)
            for server_time in (0, True, "1234"):
                with self.subTest(server_time=server_time):
                    self.probe_fixture(mode="live", allowed_account=live, accounts=["U***040"], server_time=server_time)
                    self.assert_failure(self.command("check"), "invalid_server_time", live)

    def test_live_wait_state_is_durable_visible_and_does_not_attempt_login(self):
        self.secret("live", "U" + "10203040")
        waiting = gw.state("waiting_for_2fa", 1, "ib_key_confirmation_required")
        with patch.object(gw.time, "sleep", side_effect=InterruptedError), \
             patch.object(gw.subprocess, "Popen", side_effect=AssertionError("extra login")):
            for _ in range(2):
                with self.assertRaises(InterruptedError):
                    gw.gateway_loop()
                self.assertEqual(gw.read_state(), waiting)
        # The CLI reads the same persistent state in an independent process.
        run = self.root / "run/ibgateway"
        run.mkdir()
        (run / "state.json").write_text(json.dumps(waiting))
        for command, exit_code in (("status", 0), ("check", 1)):
            result = self.command(command)
            self.assertEqual(result.returncode, exit_code)
            self.assertEqual(json.loads(result.stdout), waiting)
        reset = self.command("reset")
        self.assertEqual(reset.returncode, 0, reset.stdout + reset.stderr)
        self.assertEqual(json.loads(reset.stdout)["state"], "stopped")

    def test_tampered_config_is_rejected_before_ibc_launch(self):
        self.secret("live", "U" + "10203040")
        launches = self.root / "launches"
        environment = self.gateway_fixture(f"touch '{launches}'\n")
        configure = gw.configure

        def overwrite(config):
            configure(config)
            gw.INI.write_text(gw.INI.read_text().replace("ReadOnlyApi=yes", "ReadOnlyApi=no"))

        with patch.dict(os.environ, environment), patch.object(gw, "configure", overwrite):
            with self.assertRaisesRegex(gw.GatewayError, "^invalid_readonly_api$"):
                gw.startup()
        self.assertFalse(launches.exists())
        self.assertFalse(gw.INI.exists())

    def test_live_managed_account_rejection_ends_startup_without_retry(self):
        live = "U" + "10203040"
        self.secret("live", live)
        launches = self.root / "launches"
        listener = self.root / "listen.py"
        listener.write_text("""import socket, time
with socket.socket() as listener:
    listener.bind(("127.0.0.1", 4001))
    listener.listen()
    time.sleep(10)
""")
        environment = self.gateway_fixture(
            f"""printf 'tried\\n' >> '{launches}'
printf '1\\n' > "$FERTILE_IB_JAVA_GUARD_DIR/generation"
printf '%s\\n' 'fertile_ib_java_started 1'
printf '%s\\n' '2026-01-01 00:00:00:000 IBC: Read-Only API checkbox is already set to: true'
printf '%s\\n' '2026-01-01 00:00:00:000 IBC: Configuration tasks completed'
exec '{sys.executable}' '{listener}'
""",
        )
        self.probe_fixture(
            mode="live", allowed_account=live, error="IBKR probe failed after 5 ms: IB_MANAGED_ACCOUNT_REJECTED: fixture",
        )
        real_sleep = time.sleep
        deadline = time.monotonic() + 5

        def sleep(_seconds):
            self.assertLess(time.monotonic(), deadline, "Managed-account fixture did not reach the probe")
            if gw.read_state()["state"] in ("backoff", "needs_attention", "waiting_for_2fa"):
                self.fail("Managed account rejection should stop startup immediately")
            real_sleep(0.01)

        with patch.dict(os.environ, environment), patch.object(gw.time, "sleep", sleep):
            with self.assertRaisesRegex(gw.GatewayError, "^invalid_account_identity$"):
                gw.startup()
        self.assertEqual(launches.read_text().splitlines(), ["tried"])
        self.assertFalse(gw.INI.exists())

    def test_live_vendor_reports_writable_api_and_startup_rejects_it(self):
        self.secret("live", "U" + "10203040")
        environment = self.gateway_fixture("""printf '1\\n' > "$FERTILE_IB_JAVA_GUARD_DIR/generation"
printf '%s\\n' 'fertile_ib_java_started 1'
printf '%s\\n' '2026-01-01 00:00:00:000 IBC: Read-Only API checkbox is now set to: false'
printf '%s\\n' '2026-01-01 00:00:00:000 IBC: Configuration tasks completed'
sleep 10
""")
        real_sleep = time.sleep
        deadline = time.monotonic() + 5

        def sleep(_seconds):
            self.assertLess(time.monotonic(), deadline, "Writable fixture was not rejected")
            real_sleep(0.01)

        with patch.dict(os.environ, environment), patch.object(gw.time, "sleep", sleep), \
             patch.object(gw, "probe", side_effect=AssertionError("Probe ran before a read-only confirmation")):
            with self.assertRaisesRegex(gw.GatewayError, "^invalid_readonly_api$"):
                gw.startup()
        self.assertFalse(gw.INI.exists())

    def test_vendor_2fa_timeout_preserves_login_budget_and_requires_reset(self):
        self.secret("live", "U" + "10203040")
        launches = self.root / "launches"
        finish_fixture = self.root / "finish-fixture"
        environment = self.gateway_fixture(f"""printf '%s\\n' "$@" >> '{launches}'
printf '1\\n' > "$FERTILE_IB_JAVA_GUARD_DIR/generation"
printf '%s\\n' 'fertile_ib_java_started 1'
printf '%s\\n' '2026-01-01 00:00:00:000 IBC: Second Factor Authentication initiated'
printf '%s\\n' 'unrelated private fixture-login fixture-password'
while [ ! -e '{finish_fixture}' ]; do sleep 0.02; done
printf '%s\\n' '2026-01-01 00:03:00:000 IBC: Re-login after second factor authentication timeout not required'
exit 87
""")
        real_sleep = time.sleep
        deadline = time.monotonic() + 5

        def sleep(_seconds):
            self.assertLess(time.monotonic(), deadline, "Second-factor fixture did not park")
            current = gw.read_state()
            if current["state"] == "waiting_for_2fa":
                if not (gw.RUN / "process.json").exists():
                    raise InterruptedError
                self.assertEqual(current["attempts"], 0)
                finish_fixture.touch()
            if current["state"] in ("backoff", "needs_attention"):
                self.fail(f"Unexpected state after IB Key prompt: {current}")
            real_sleep(0.01)

        with patch.dict(os.environ, environment), patch.object(gw.time, "sleep", sleep):
            for _ in range(2):
                with self.assertRaises(InterruptedError):
                    gw.startup()
                waiting = gw.read_state()
                self.assertEqual(waiting["state"], "waiting_for_2fa")
                self.assertEqual(waiting["attempts"], 0)
                self.assertEqual(waiting["code"], "ib_key_confirmation_required")
        args = launches.read_text().splitlines()
        self.assertEqual(args.count("--mode=live"), 1)
        self.assertEqual(args.count("--on2fatimeout=exit"), 1)
        self.assertNotIn("--mode=paper", args)
        self.assertTrue(finish_fixture.is_file())
        self.assertFalse(gw.INI.exists())
        events = (gw.LOG / "events.jsonl").read_text()
        for data in ("fixture-login", "fixture-password", "unrelated private"):
            self.assertNotIn(data, events)

    def test_live_2fa_success_and_daily_restart_require_a_fresh_probe(self):
        live = "U" + "10203040"
        self.secret("live", live)
        approval = self.root / "confirmation-fixture"
        generations = self.root / "generations"
        environment = self.gateway_fixture("""for option in "$@"; do
    case $option in
        --java-path=*) java="${option#*=}/java" ;;
        --ibc-ini=*) ini="${option#*=}" ;;
    esac
done
"$java" ibcalpha.ibc.IbcGateway "$ini" live || exit "$?"
exec "$java" -Drestart=synthetic-token ibcalpha.ibc.IbcGateway "$ini" live
""")
        self.write_executable(self.root / "tools/ibgateway/1/jre/bin/java", f"""import os, socket, sys, time
from pathlib import Path

guard = Path(os.environ["FERTILE_IB_JAVA_GUARD_DIR"])
generation = (guard / "generation").read_text()
assert "ReadOnlyApi=yes" in Path(sys.argv[-2]).read_text().splitlines()
with Path({str(generations)!r}).open("a") as record:
    record.write(generation)

if generation == "1\\n":
    print("2026-01-01 00:00:00:000 IBC: Second Factor Authentication initiated", flush=True)
    while not Path({str(approval)!r}).is_file():
        time.sleep(0.01)
print("2026-01-01 00:00:10:000 IBC: Read-Only API checkbox is already set to: true", flush=True)
print("2026-01-01 00:00:10:000 IBC: Configuration tasks completed", flush=True)

with socket.socket() as listener:
    listener.bind(("127.0.0.1", 4001))
    listener.listen()
    while not (guard / "restart-allowed").is_file() or generation == "2\\n":
        time.sleep(0.01)
""", shebang=f"#!{sys.executable}")
        self.probe_fixture(mode="live", allowed_account=live, accounts=["U***040"])
        real_sleep = time.sleep
        deadline = time.monotonic() + 10
        completed = False

        def sleep(_seconds):
            nonlocal completed
            if completed:
                real_sleep(0.01)
                return
            self.assertLess(time.monotonic(), deadline, "Live fixture did not complete both generations")
            current = gw.read_state()
            if current["state"] == "waiting_for_2fa":
                self.assertEqual(current["attempts"], 0)
                approval.touch()
            for grant in gw.RUN.glob("java-*/restart-allowed"):
                try:
                    value = grant.read_text()
                except FileNotFoundError:
                    continue
                if value == "2\n":
                    self.assertEqual(current["state"], "ready")
                    self.assertEqual(current["attempts"], 0)
                    completed = True
                    raise InterruptedError
            self.assertNotEqual(current["state"], "needs_attention")
            real_sleep(0.01)

        with patch.dict(os.environ, environment), patch.object(gw.time, "sleep", sleep):
            with self.assertRaises(InterruptedError):
                gw.startup()
        self.assertTrue(approval.is_file())
        self.assertEqual(generations.read_text().splitlines(), ["1", "2"])
        self.assertFalse(gw.INI.exists())
        self.assertFalse((gw.RUN / "process.json").exists())

    def test_retry_budget_survives_launcher_restart_and_requires_operator_reset(self):
        gw.state("startup", gw.BUDGET)
        # Stop the test at its first park. No vendor login or X server is started.
        with patch.object(gw.time, "sleep", side_effect=InterruptedError), \
             patch.object(gw.subprocess, "Popen", side_effect=AssertionError("extra login")):
            for _ in range(2):
                with self.assertRaises(InterruptedError):
                    gw.gateway_loop()
                self.assertEqual(gw.read_state()["state"], "needs_attention")
                self.assertEqual(gw.read_state()["attempts"], gw.BUDGET)
        with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink):
            self.assertEqual(gw.main("reset"), 0)
        self.assertEqual(gw.read_state()["attempts"], 0)

    def gateway_fixture(self, body):
        fixture = self.root / "fixtures"
        fixture.mkdir()
        self.write_executable(self.root / "tools/ibgateway/1/jre/bin/java", "exit 1\n")
        self.write_executable(self.root / "tools/ibc/1/scripts/ibcstart.sh", body)
        (self.root / "tools/ibc/1/IBC.jar").touch()
        self.write_executable(self.root / "current/bin/finance-ib", "exit 1\n")
        self.write_executable(fixture / "xdpyinfo", "exit 0\n")
        subprocess.run(["cc", "-shared", "-fPIC", REPO / "deploy/ibgateway/loopback.c",
                        "-ldl", "-o", gw.POLICY], check=True)
        return dict(PATH=str(fixture) + ":" + os.environ["PATH"], IB_GATEWAY_VERSION="1", IBC_VERSION="1")

    def test_three_failed_processes_stop_even_after_supervisor_restart(self):
        self.secret(legacy=True)
        attempts = self.root / "attempts"
        environment = self.gateway_fixture(f"echo tried >> '{attempts}'\nexit 1\n")
        saved_sleep = time.sleep
        backoffs = []
        def sleep(seconds):
            current = gw.read_state()["state"]
            if current == "needs_attention":
                raise InterruptedError()
            if current == "backoff":
                backoffs.append(seconds)
            saved_sleep(.01)
        with patch.dict(os.environ, environment), patch.object(gw.time, "sleep", sleep):
            for _ in range(2):
                with self.assertRaises(InterruptedError):
                    gw.startup()
        self.assertEqual(attempts.read_text().splitlines(), ["tried"] * 3)
        self.assertEqual(backoffs, [5, 20])
        self.assertFalse(gw.INI.exists())
        self.assertEqual(gw.read_state()["code"], "login_or_2fa")

    def test_offline_install_fails_on_corrupted_input_with_no_installed_files(self):
        cache = self.root / "cache/downloads/ibgateway"
        cache.mkdir(parents=True)
        (cache / "ibgateway-10.50.1g-standalone-linux-x64.sh").write_bytes(b"invalid")
        for mode in ("--offline", "--verify-only"):
            result = subprocess.run([REPO / "scripts/install-ibgateway.sh", mode],
                                    env=self.env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("FAILED", result.stdout)
        self.assertEqual(list((self.root / "tools").iterdir()), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
