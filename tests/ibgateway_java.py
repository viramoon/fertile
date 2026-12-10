"""Offline tests for the IBC wrapper's JVM generation guard."""
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

GUARD = Path(__file__).resolve().parents[1] / "scripts/ibgateway-java"
STARTED = "fertile_ib_java_started {}\njava stub\n"
REJECTED = "fertile_ib_java_start_rejected\n"
READONLY_REJECTED = "fertile_ib_java_readonly_rejected\n"


class GatewayJava(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.guard_dir = Path(directory.name)
        java = self.guard_dir / "fake-java"
        java.write_text("""#!/bin/sh
case "$1" in
    -XshowSettings:properties) ;;
    *) read_ini=no
       for arg do
           case "$arg" in
               /proc/self/fd/*) test "$(cat "$arg")" = "ReadOnlyApi=yes" || exit 1; read_ini=yes ;;
           esac
       done
       test "$read_ini" = yes || exit 1 ;;
esac
printf 'java stub\\n'
""")
        java.chmod(0o700)
        self.ini = self.guard_dir / "config.ini"
        self.ini.write_text("ReadOnlyApi=yes\n")
        self.gateway = ("-cp", "/fake/gateway.jar", "ibcalpha.ibc.IbcGateway", str(self.ini), "live")
        self.env = dict(os.environ, FERTILE_IB_REAL_JAVA=str(java), FERTILE_IB_JAVA_GUARD_DIR=str(self.guard_dir),
                        FERTILE_IB_INI_SHA256=hashlib.sha256(self.ini.read_bytes()).hexdigest())
        self.generation = self.guard_dir / "generation"
        self.permission = self.guard_dir / "restart-allowed"

    def launch(self, *args):
        return subprocess.run([GUARD, *args], env=self.env, capture_output=True, text=True, check=False)

    def assert_rejected(self, *args):
        result = self.launch(*args)
        self.assertEqual((result.returncode, result.stdout), (77, REJECTED))

    def test_version_checks_preserve_first_start(self):
        digest = self.env.pop("FERTILE_IB_INI_SHA256")
        for _ in range(2):
            result = self.launch("-XshowSettings:properties")
            self.assertEqual((result.returncode, result.stdout), (0, "java stub\n"))
        self.env["FERTILE_IB_INI_SHA256"] = digest
        self.assertFalse(self.generation.exists())
        result = self.launch(*self.gateway)
        self.assertEqual((result.returncode, result.stdout), (0, STARTED.format(1)))
        self.assertEqual(self.generation.read_text(), "1\n")
        self.assert_rejected(*self.gateway)

    def test_only_fresh_permission_authorizes_another_warm_start(self):
        self.launch(*self.gateway).check_returncode()
        warm = ("-Drestart=synthetic-token-path", *self.gateway)
        self.assert_rejected(*warm)
        self.permission.write_text("1\n")
        self.assert_rejected(*self.gateway)
        self.assertEqual(self.launch(*warm).stdout, STARTED.format(2))
        self.assertEqual(self.generation.read_text(), "2\n")
        self.assertFalse(self.permission.exists())
        self.permission.write_text("1\n")
        self.assert_rejected(*warm)
        self.permission.write_text("2\n")
        self.assertEqual(self.launch(*warm).stdout, STARTED.format(3))
        self.assertEqual(self.generation.read_text(), "3\n")

    def test_first_start_can_resume_an_existing_session_token(self):
        result = self.launch("-Drestart=synthetic-token-path", *self.gateway)
        self.assertEqual((result.returncode, result.stdout), (0, STARTED.format(1)))
        self.assertEqual(self.generation.read_text(), "1\n")
        self.assert_rejected("-Drestart=synthetic-token-path", *self.gateway)

    def test_unexpected_launch_cannot_spend_a_generation(self):
        for prefix in ("-jar", "@args", "SyntheticOtherMain", "--module=other"):
            with self.subTest(prefix=prefix):
                self.assert_rejected(prefix, *self.gateway)
        self.assert_rejected(*self.gateway[:2], "ibcalpha.ibc.IbcTws", *self.gateway[-2:])
        self.assert_rejected("-Drestart=one", "-Drestart=two", *self.gateway)
        self.assert_rejected(*self.gateway, "unexpected")
        self.assert_rejected(*self.gateway[:-1], "paper")
        self.assertFalse(self.generation.exists())

    def test_unsafe_configuration_is_rejected_before_any_generation(self):
        original = self.ini.read_bytes()
        self.ini.write_bytes(b"ReadOnlyApi=no\n")
        result = self.launch(*self.gateway)
        self.assertEqual((result.returncode, result.stdout), (77, READONLY_REJECTED))
        self.assertFalse(self.generation.exists())
        self.ini.write_bytes(original)
        self.launch(*self.gateway).check_returncode()
        self.permission.write_text("1\n")
        self.ini.unlink()
        result = self.launch("-Drestart=synthetic-token-path", *self.gateway)
        self.assertEqual((result.returncode, result.stdout), (77, READONLY_REJECTED))
        self.assertEqual(self.generation.read_text(), "1\n")
        self.assertTrue(self.permission.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
