"""Exercise age and the rclone transport with disposable local fixtures."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from backup_crypt import AgeCipher, BackupRemote, CryptError, backup_credentials


RCLONE = shutil.which(os.environ.get("FERTILE_TEST_RCLONE", "rclone"))
AGE = shutil.which(os.environ.get("FERTILE_TEST_AGE", "age"))
AGE_KEYGEN = shutil.which(os.environ.get("FERTILE_TEST_AGE_KEYGEN", "age-keygen"))


class BackupTransportTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="fertile-transport-test-", dir="/tmp")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.raw = self.root / "raw"
        self.config = self.root / "test-rclone.conf"
        self.remote_name = f"fixture:{self.raw}"
        self.write_config()

    def write_config(self, settings="type = local\n"):
        self.config.write_text(f"[fixture]\n{settings}", encoding="utf-8")
        self.config.chmod(0o600)

    def remote(self, binary=RCLONE or "/unused/rclone", account=""):
        return BackupRemote(binary, self.config, self.remote_name, account)

    @unittest.skipUnless(RCLONE, "Install rclone or set FERTILE_TEST_RCLONE")
    def test_immutable_upload_and_idempotent_cleanup(self):
        remote = self.remote()
        self.assertEqual(remote.list_dirs(), [])
        self.assertEqual(remote.list_files("missing"), {})
        src = self.root / "marker"
        dst = self.root / "restored-marker"
        src.write_bytes(b"first synthetic upload")
        with patch.dict(os.environ, {"RCLONE_CONFIG_FIXTURE_TYPE": "drive", "RCLONE_CONFIG": "/unused/config"}):
            remote.upload(src, "points/first/commit")
        src.write_bytes(b"this larger version cannot overwrite")
        with self.assertRaises(CryptError):
            remote.upload(src, "points/first/commit")
        remote.download("points/first/commit", dst)
        self.assertEqual(dst.read_bytes(), b"first synthetic upload")
        remote.delete("points/first/commit")
        remote.delete("points/first/commit")
        self.assertEqual(remote.list_files("points/first"), {})
        remote.purge("points/first")
        remote.purge("points/first")
        self.assertEqual(remote.list_dirs("points"), [])
        with self.assertRaises(CryptError):
            remote.purge("")

    def test_requires_private_config_and_drive_token(self):
        self.config.unlink()
        with self.assertRaisesRegex(CryptError, "configuration is missing") as missing:
            self.remote()
        self.assertEqual(missing.exception.code, "key_missing")
        self.write_config("type = drive\nroot_folder_id = fixture\n")
        with self.assertRaisesRegex(CryptError, "private Drive account"):
            BackupRemote("/unused/rclone", self.config, "fixture:", "")
        account = "local-fixture" + "@" + "example.invalid"
        with self.assertRaisesRegex(CryptError, "OAuth token is missing") as missing:
            BackupRemote("/unused/rclone", self.config, "fixture:", account)
        self.assertEqual(missing.exception.code, "key_missing")

    def test_rejects_crypt_credentials_and_nondedicated_profiles(self):
        for settings in ("type = crypt\n", "type = alias\n", "type = drive\n",
                         "type = drive\nroot_folder_id = fixture\nteam_drive = fixture\n",
                         "type = local\npassword = invalid-fixture\n"):
            with self.subTest(settings=settings):
                self.write_config(settings)
                with self.assertRaisesRegex(CryptError, "dedicated private Drive or local test profile"):
                    self.remote()
        self.write_config("type = local\n\n[unrelated]\ntype = crypt\n")
        with self.assertRaisesRegex(CryptError, "only the named backup profile"):
            self.remote()

    def test_rejects_config_permissions_and_symlinks(self):
        remote = self.remote()
        self.config.chmod(0o640)
        with self.assertRaisesRegex(CryptError, "owner-only regular file"):
            remote.list_dirs()
        self.config.chmod(0o600)
        alias = self.root / "config-alias"
        alias.symlink_to(self.config)
        with self.assertRaisesRegex(CryptError, "owner-only regular file"):
            BackupRemote(remote.binary, alias, self.remote_name, "")

    def test_refuses_configuration_changes_mid_operation(self):
        src = self.root / "marker"
        src.write_bytes(b"synthetic private payload")
        remote = self.remote()
        self.write_config("type = local\ndescription = changed\n")
        with self.assertRaisesRegex(CryptError, "configuration changed"):
            remote.upload(src, "points/first/commit")
        self.assertFalse(self.raw.exists())

    def test_rejects_unsafe_local_destination(self):
        alias = self.root / "alias"
        alias.symlink_to(self.raw)
        for path in ("", "/", "relative", str(alias)):
            with self.subTest(path=path):
                with self.assertRaisesRegex(CryptError, "dedicated absolute directory"):
                    BackupRemote("/unused/rclone", self.config, f"fixture:{path}", "")

    def test_insufficient_local_capacity(self):
        remote = self.remote()
        remote.capacity(1)
        free = shutil.disk_usage(self.root).free
        with self.assertRaisesRegex(CryptError, "capacity") as insufficient:
            remote.capacity(free + 1024 ** 3)
        self.assertEqual(insufficient.exception.code, "capacity")
        self.assertFalse(self.raw.exists())

    def test_redacts_subprocess_output(self):
        stub = self.root / "rclone-failure"
        stub.write_text("#!/bin/sh\nprintf 'test-secret-marker' >&2\nexit 1\n", encoding="utf-8")
        stub.chmod(0o700)
        failing = self.remote(str(stub))
        with self.assertRaises(CryptError) as failure:
            failing.list_dirs()
        self.assertNotIn("test-secret-marker", str(failure.exception))
        self.assertEqual(str(failure.exception), "Encrypted remote operation failed (lsjson).")

    def test_credentials_ignore_ambient_values_and_reject_unexpected_keys(self):
        path = self.root / "backup.env"
        path.touch(mode=0o600)
        with patch.dict(os.environ, {"AGE_RECIPIENT": "unused-fixture", "DRIVE_ACCOUNT": "unused-fixture"}):
            with self.assertRaisesRegex(CryptError, "recipient is missing") as missing:
                backup_credentials(path)
        self.assertEqual(missing.exception.code, "key_missing")
        path.write_text("AGE_IDENTITY=unused-fixture\n")
        with self.assertRaisesRegex(CryptError, "Invalid backup environment file"):
            backup_credentials(path)
        path.write_text("AGE_RECIPIENT=unused-fixture\n")
        with self.assertRaisesRegex(CryptError, "native age X25519 recipient"):
            backup_credentials(path)


@unittest.skipUnless(AGE and AGE_KEYGEN, "Install age and age-keygen")
class AgeCipherTest(unittest.TestCase):
    def test_recipient_only_encrypts_and_temporary_identity_decrypts(self):
        with tempfile.TemporaryDirectory(prefix="fertile-age-test-", dir="/tmp") as temporary:
            root = Path(temporary)
            identity = root / "identity"
            subprocess.run([AGE_KEYGEN, "-o", identity], check=True, capture_output=True)
            recipient = subprocess.check_output([AGE_KEYGEN, "-y", identity], text=True).strip()
            identity.chmod(0o600)
            settings = root / "backup.env"
            settings.write_text(f"AGE_RECIPIENT={recipient}\nDRIVE_ACCOUNT=\n")
            settings.chmod(0o600)
            self.assertEqual(backup_credentials(settings), (recipient, ""))
            source, sealed, output = (root / name for name in ("plaintext", "encrypted", "decoded"))
            marker = b"synthetic marker with no production data"
            source.write_bytes(marker)
            cipher = AgeCipher(AGE, recipient)
            cipher.encrypt(source, sealed)
            self.assertTrue(sealed.read_bytes().startswith(b"age-encryption.org/v1\n"))
            self.assertNotIn(marker, sealed.read_bytes())
            with self.assertRaisesRegex(CryptError, "temporary age identity"):
                cipher.decrypt(sealed, output)
            self.assertFalse(output.exists())
            AgeCipher(AGE, recipient, identity).decrypt(sealed, output)
            self.assertEqual(output.read_bytes(), marker)


if __name__ == "__main__":
    unittest.main()
