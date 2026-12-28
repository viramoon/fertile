"""Isolated installation, rollback compatibility and real exec/lock regression checks."""

from contextlib import redirect_stderr, redirect_stdout, nullcontext
import base64
import json
from io import StringIO
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import admin_host as host
import admin_transaction as trx
import admin_upgrade
import controller_handoff as handoff
import fertile_admin as cli
import release_control as protocol
from release_identity import digest, fingerprint

VERSION = "v7.4.5"
OLD, NEW = "a" * 40, "b" * 40


def parse(*args):
    return cli.parser().parse_args(args)


class Delivery(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.directory = self.base / "offline"
        self.directory.mkdir()
        for name in protocol.release_assets(VERSION) | {
            "SHA256SUMS",
            "SHA256SUMS.sigstore.json",
        }:
            (self.directory / name).write_bytes(b"sample")
        self.assets = {
            name: digest(self.directory / name)
            for name in protocol.release_assets(VERSION)
        }

    def test_source_defaults_are_explicit_and_not_main(self):
        for command in (("install", "production"), ("upgrade",)):
            args = parse(*command, "--from-source")
            with patch.object(cli, "latest", return_value=VERSION):
                self.assertEqual(cli.identifier(args), VERSION)
            with (
                patch.object(cli, "latest", return_value=None),
                self.assertRaises(ValueError),
            ):
                cli.identifier(parse(*command, "--from-source"))
            with patch.object(cli, "latest", side_effect=AssertionError):
                self.assertEqual(
                    cli.identifier(parse(*command, "--from-source", "--commit", NEW)),
                    NEW,
                )
        self.assertFalse(parse("upgrade").maintenance)
        self.assertTrue(parse("upgrade", "--hot").hot)
        self.assertTrue(parse("upgrade", "--maintenance").maintenance)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            parse("upgrade", "--hot", "--maintenance")
        self.assertEqual(parse("upgrade-status").action, "upgrade-status")

    def test_unpublished_source_commit_uses_only_preapproved_controller(self):
        pin = self.base / (NEW + ".sha256")
        requested = []
        corrupt = False

        def contents(url):
            path, revision = url.removeprefix("contents/").split("?ref=")
            self.assertIn(path, protocol.CONTROL)
            self.assertEqual(revision, NEW)
            requested.append(path)
            blob = (ROOT / path).read_bytes()
            if corrupt and path == "scripts/fertile_admin.py":
                blob += b"# not approved"
            return {
                "type": "file",
                "path": path,
                "encoding": "base64",
                "size": len(blob),
                "content": base64.encodebytes(blob).decode("ascii"),
            }

        with (
            patch.object(cli, "SOURCE_PINS", self.base),
            patch.object(host, "LIB", self.base),
            patch.object(host, "trusted"),
            patch.object(protocol, "protected_file") as checked,
            patch.object(cli, "github", side_effect=contents),
            patch.object(cli, "latest", side_effect=AssertionError),
        ):
            self.assertEqual(cli.source_controller(NEW), host.CONTROL_ROOT)
            self.assertFalse(requested)
            expected = protocol.controller_id(ROOT)
            pin.write_text(expected + "\n")
            cli.source_controller(NEW, dry_run=True)
            checked.assert_called_with(pin)
            self.assertFalse((self.base / "controllers").exists())
            self.assertEqual(requested, list(protocol.CONTROL))
            corrupt = True
            with self.assertRaisesRegex(ValueError, "独立审批摘要"):
                cli.source_controller(NEW)
            self.assertFalse((self.base / "controllers").exists())
            corrupt = False
            self.assertEqual(
                cli.source_controller(NEW), self.base / "controllers" / expected
            )
            self.assertEqual(cli.source_controller(OLD), host.CONTROL_ROOT)

    def test_unapproved_checkout_cannot_select_a_different_controller(self):
        trusted = protocol.controller_id(ROOT)
        source = self.base / "install.sh"
        source.write_bytes(protocol.installer(ROOT))
        checkout = self.base / "checkout"
        protocol.write_control(source, checkout)
        protocol.require_source_controller(checkout, trusted)
        script = checkout / "scripts/fertile_admin.py"
        script.write_text("raise SystemExit('unapproved')\n")
        with self.assertRaisesRegex(ValueError, "独立批准"):
            protocol.require_source_controller(checkout, trusted)
        script.unlink()
        script.symlink_to(ROOT / "scripts/fertile_admin.py")
        with self.assertRaises(ValueError):
            protocol.require_source_controller(checkout, trusted)

    def test_source_pins_the_signed_tag_commit_before_build(self):
        args = parse("upgrade", "--from-source", "--version", VERSION)
        tag = {"tag": VERSION, "object": {"type": "commit", "sha": NEW}}
        ref = {"object": {"type": "tag", "sha": OLD}}
        with (
            patch.object(cli, "transfer", return_value={"release": {"fertile": NEW}}),
            patch.object(cli, "checked_controller", return_value=self.base),
            patch.object(
                cli, "github", side_effect=[ref, tag, ref, tag | {"tag": "v1.0.0"}]
            ),
        ):
            self.assertEqual(cli.signed_source(args, self.base), self.base)
            self.assertEqual(args.commit, NEW)
            with self.assertRaises(ValueError):
                cli.signed_source(args, self.base)

    def test_protected_absolute_offline_directory_and_no_candidate_fallback(self):
        for path in ("relative", str(self.directory)):
            with self.assertRaises(ValueError):
                cli.identifier(parse("upgrade", "--package-dir", path))
        with (
            patch.object(host, "trusted"),
            patch.object(protocol, "protected_file"),
            patch.object(cli, "github", side_effect=AssertionError),
        ):
            for command in (("install", "production"), ("upgrade",)):
                base = (*command, "--package-dir", str(self.directory))
                self.assertEqual(cli.identifier(parse(*base)), VERSION)
                for other in (
                    ("--version", "v2.0.0"),
                    ("--from-source",),
                    ("--commit", NEW),
                    ("--candidate-dir", "/var/lib/test"),
                    ("--trust-key", "/root/drill.pub"),
                ):
                    with self.subTest(other=other), self.assertRaises(ValueError):
                        cli.identifier(parse(*base, *other))
            (self.directory / "SHA256SUMS.sig").touch()
            with self.assertRaises(ValueError):
                cli.offline_version(self.directory)
            (self.directory / "SHA256SUMS.sig").unlink()
            (self.directory / "RELEASE-NOTES.md").unlink()
            with self.assertRaises(ValueError):
                cli.offline_version(self.directory)

    def test_offline_verifier_is_pinned_and_never_contacts_github(self):
        sums = self.directory / "SHA256SUMS"
        sums.write_text("".join(f"{d}  {n}\n" for n, d in self.assets.items()))
        binary = self.directory / "cosign"
        binary.write_bytes(b"untrusted")
        with (
            patch.object(protocol, "protected_file"),
            patch.object(shutil, "copyfile"),
            patch.object(protocol, "fetch", side_effect=AssertionError),
            patch.object(subprocess, "run") as run,
        ):
            with self.assertRaisesRegex(ValueError, "cosign"):
                protocol.authenticate(self.directory, VERSION, offline=True)
            run.assert_not_called()
            with patch.object(protocol, "COSIGN_SHA", digest(binary)):
                self.assertEqual(
                    protocol.authenticate(self.directory, VERSION, offline=True),
                    self.assets,
                )
            command = run.call_args.args[0]
            self.assertIn("--offline", command)
            self.assertIn("--trusted-root", command)
            self.assertIn("https://token.actions.githubusercontent.com", command)
            self.assertIn(
                f"https://github.com/viramoon/fertile/.github/workflows/release.yml@refs/tags/{VERSION}",
                command,
            )
            with self.assertRaises(ValueError):
                protocol.authenticate(
                    self.directory, VERSION, self.base / "drill.pub", offline=True
                )

    def test_all_signed_assets_are_needed_before_install(self):
        args = parse(
            "upgrade", "--version", VERSION, "--package-dir", str(self.directory)
        )
        with (
            patch.object(protocol, "authenticate", return_value=self.assets) as auth,
            patch.object(protocol, "fetch", side_effect=AssertionError),
            patch.object(
                protocol,
                "verify_release",
                return_value={
                    "compressed_size": 6,
                    "asset": protocol.archive_name(VERSION),
                },
            ) as verify,
        ):

            def transfer():
                with TemporaryDirectory() as tmp:
                    cli.transfer(args, Path(tmp))

            transfer()
            self.assertTrue(auth.call_args.kwargs["offline"])
            self.assertIsNone(auth.call_args.args[2])
            verify.assert_called_once()
            for name in self.assets:
                path = self.directory / name
                path.write_bytes(b"damaged")
                with self.subTest(name=name), self.assertRaises(ValueError):
                    transfer()
                path.write_bytes(b"sample")
            verify.assert_called_once()
            auth.return_value = dict(self.assets, other="f" * 64)
            with self.assertRaises(ValueError):
                transfer()

    def test_one_file_installer_does_not_need_a_checkout(self):
        script = self.base / "install.sh"
        script.write_bytes(protocol.installer(ROOT))
        result = subprocess.run(
            ["bash", script, "production", "--help"],
            cwd=self.base,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("--package-dir", result.stdout)
        self.assertIn("--migrate-controller", result.stdout)
        self.assertFalse((self.base / "scripts").exists())

    def test_source_dry_run_does_not_install_or_execute_target_code(self):
        args = parse("upgrade", "--from-source", "--commit", NEW, "--dry-run")
        with (
            patch.object(cli, "check_remote"),
            patch.object(cli, "transfer", side_effect=AssertionError),
            patch.object(host, "install_dependencies", side_effect=AssertionError),
            patch.object(trx, "systemctl", side_effect=AssertionError),
            patch.object(
                admin_upgrade, "preview", return_value={"stop": "待验证"}
            ) as preview,
            redirect_stdout(StringIO()) as output,
        ):
            cli.preview_delivery(args, NEW)
            preview.assert_called_once_with(None, maintenance=False, hot=False)
            self.assertIn("待验证", output.getvalue())


class Handoff(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.state = self.base / "state"
        self.state.mkdir()
        (self.base / "run").mkdir()
        self.enterContext(
            patch.multiple(
                host,
                ROOT=self.base,
                STATE=self.state,
                LIB=self.base,
                LAUNCHER=self.base / "bin/fertile",
            )
        )
        self.enterContext(
            patch.multiple(trx, STATE=self.state, PENDING=self.state / "pending.json")
        )
        self.enterContext(redirect_stdout(StringIO()))

    def test_legacy_receipt_and_controller_only_migration(self):
        legacy = self.base / "legacy"
        old = {}
        for name in set(protocol.CONTROL) - set(protocol.HANDOFF_CONTROL):
            path = legacy / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, path)
            old[name] = digest(path)
        self.assertEqual(protocol.controller_id(legacy), fingerprint(old))
        with (
            patch.object(os, "geteuid", return_value=0),
            patch.object(host, "lock", return_value=nullcontext()),
            patch.object(host, "trusted"),
            patch.object(protocol, "protected_file"),
            patch.object(trx, "current", return_value=OLD),
            patch.object(trx, "controller", return_value=legacy),
            patch.object(trx, "owned"),
            patch.object(trx, "verify"),
            patch.object(trx, "systemctl", side_effect=AssertionError),
        ):
            handoff.migrate(True)
            self.assertFalse(host.LAUNCHER.exists())
            handoff.migrate(False)
            self.assertIn(protocol.controller_id(ROOT), host.LAUNCHER.read_text())
            self.assertIn(
                " recover", host.LAUNCHER.with_name("fertile-recover").read_text()
            )
            self.assertEqual(protocol.controller_id(legacy), fingerprint(old))
            self.assertFalse(trx.PENDING.exists())
            trx.PENDING.touch()
            with self.assertRaises(ValueError):
                handoff.migrate(False)
        (legacy / protocol.HANDOFF_CONTROL[0]).touch()
        with self.assertRaises(FileNotFoundError):
            protocol.controller_id(legacy)

    def test_protocol_mismatch_and_modified_controller_block_execution(self):
        with patch.object(host, "trusted"), patch.object(protocol, "protected_file"):
            controller = host.deploy_control(ROOT)
            self.assertEqual(handoff.verified(controller.name), controller)
            manifest = controller / "scripts/controller-protocol.json"
            manifest.write_text('{"handoff":1,"recovery":2}')
            with self.assertRaises(ValueError):
                handoff.compatibility(controller)
            with self.assertRaises(ValueError):
                handoff.verified(controller.name)

    def test_exec_keeps_same_pid_and_two_real_kernel_locks(self):
        # Run the actual exec in an unprivileged child with a disposable receiver.
        receiver = self.base / "scripts/controller_handoff.py"
        receiver.parent.mkdir()
        receiver.write_text("""import fcntl, os, sys
from pathlib import Path
base = Path(__file__).resolve().parents[1]
for name,fd in zip(('a','b'), sys.argv[2:], strict=True):
    assert os.path.samestat(os.fstat(int(fd)), (base/name).stat())
    with (base/name).open() as second:
        try:
            fcntl.flock(second, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            continue
        raise AssertionError("lock lost across exec")
print(os.getpid(), sys.argv[1])
""")
        sender = """import sys,os,fcntl
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import controller_handoff as ch
base = Path(sys.argv[2])
ch.read_record = lambda: {'controller':'fixture'}
ch.verified = lambda key: base
fds = [os.open(base/name, os.O_RDWR|os.O_CREAT, 0o600) for name in ('a','b')]
for fd in fds:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
ch.launch(fds, 'upgrade')
"""
        with subprocess.Popen(
            [
                sys.executable,
                "-IB",
                "-c",
                sender,
                str(ROOT / "scripts"),
                str(self.base),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as process:
            out, error = process.communicate(timeout=15)
            self.assertEqual(process.returncode, 0, error)
            self.assertEqual(out.strip(), f"{process.pid} upgrade")

    def test_receiver_rechecks_lock_identity_and_target_before_acknowledging(self):
        (self.state / "installation.json").write_text(
            json.dumps({"root": str(self.base)})
        )
        record = dict(
            target=NEW,
            previous=OLD,
            controller="new",
            bootstrap="old",
            hot=True,
            maintenance=False,
        )
        handoff.journal().touch()
        with (
            (self.state / "operation.lock").open("wb") as outer,
            (self.base / "run/control.lock").open("wb") as inner,
            patch.object(os, "geteuid", return_value=0),
            patch.object(host, "safe_root", return_value=self.base),
            patch.object(handoff, "read_record", return_value=record),
            patch.object(handoff, "verified", return_value=host.CONTROL_ROOT),
            patch.object(trx, "current", side_effect=[OLD, OLD, OLD, NEW]),
            patch.object(trx, "verify") as verify,
            patch.object(
                admin_upgrade,
                "apply",
                return_value={"phase": "accepted", "target": NEW},
            ) as apply,
        ):
            locks = outer.fileno(), inner.fileno()
            with self.assertRaisesRegex(ValueError, "升级锁"):
                handoff.execute("upgrade", locks[::-1])
            verify.assert_not_called()
            apply.assert_not_called()
            with self.assertRaisesRegex(ValueError, "未确认目标版本"):
                handoff.execute("upgrade", locks)
            self.assertTrue(handoff.journal().exists())
            handoff.execute("upgrade", locks)
            self.assertFalse(handoff.journal().exists())
            verify.assert_called_with(NEW)
            apply.assert_called_with(NEW, maintenance=False, hot=True)
            self.assertFalse(any(os.get_inheritable(fd) for fd in locks))

    def test_interrupted_handoff_resumes_only_the_bound_transaction(self):
        (self.state / "installation.json").write_text(
            json.dumps({"root": str(self.base)})
        )
        record = dict(
            target=NEW,
            previous=OLD,
            controller="new",
            bootstrap="old",
            hot=True,
            maintenance=False,
        )
        with (
            patch.object(os, "geteuid", return_value=0),
            patch.object(host, "safe_root", return_value=self.base),
            patch.object(handoff, "check_locks"),
            patch.object(handoff, "read_record", return_value=record),
            patch.object(handoff, "verified", return_value=host.CONTROL_ROOT),
            patch.object(trx, "current", return_value=OLD),
            patch.object(trx, "verify"),
            patch.object(trx, "owned"),
            patch.object(trx, "check_running"),
            patch.object(
                trx, "recover", side_effect=lambda c: trx.PENDING.unlink()
            ) as recover,
            patch.object(admin_upgrade, "apply", side_effect=AssertionError),
        ):
            handoff.journal().touch()
            handoff.execute("recover", (10, 11))
            recover.assert_not_called()
            self.assertFalse(handoff.journal().exists())
            handoff.journal().touch()
            trx.PENDING.write_text(json.dumps({"target": OLD, "previous": NEW}))
            with self.assertRaises(ValueError):
                handoff.execute("retry", (10, 11))
            self.assertTrue(handoff.journal().exists())
            trx.PENDING.write_text(json.dumps({"target": NEW, "previous": OLD}))
            with self.assertRaisesRegex(RuntimeError, "已经恢复上一个健康版本"):
                handoff.execute("retry", (10, 11))
            self.assertFalse(handoff.journal().exists())
            recover.assert_called_once()


if __name__ == "__main__":
    unittest.main()
