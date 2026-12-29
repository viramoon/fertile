"""Recovery points with generated SQLite data, synthetic dumps and an age-encrypted local remote."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import backup
import backup_remote as remote_backup
from backup_crypt import AgeCipher, BackupRemote, CryptError
from backup_wal import WAL_ROOT, activate_wal

RCLONE = shutil.which(os.environ.get("FERTILE_TEST_RCLONE", "rclone"))
AGE = shutil.which(os.environ.get("FERTILE_TEST_AGE", "age"))
AGE_KEYGEN = shutil.which(os.environ.get("FERTILE_TEST_AGE_KEYGEN", "age-keygen"))
TEST_POSTGRES = os.environ.get("FERTILE_TEST_POSTGRES") == "1"
TEST_WAL = os.environ.get("FERTILE_BACKUP_TEST_WAL")
UTC = timezone.utc


class RecipientOnlyChecks(unittest.TestCase):
    def test_snapshot_export_rejects_strategy_cache_before_receiving_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            private = root / "private-strategies"
            with patch.object(remote_backup, "read_journal", return_value={"synthetic": True}), \
                    patch.object(remote_backup, "stage_restore", side_effect=AssertionError("unexpected remote read")) as stage:
                for target in (private, private / "restored"):
                    with self.subTest(child=target.name), self.assertRaisesRegex(ValueError, "strategy cache"):
                        args = SimpleNamespace(snapshot_to=target, point="latest")
                        remote_backup.run_restore(args, root, "test", None, root)
                    self.assertFalse(target.exists())
                    private.mkdir(exist_ok=True)
                stage.assert_not_called()
                self.assertEqual(list(private.iterdir()), [])

    def test_configuration_refuses_public_permissions_on_backup_env(self):
        with tempfile.TemporaryDirectory(prefix="fertile-backup-config-", dir="/tmp") as temporary:
            root = Path(temporary)
            directory = root / "secrets"
            directory.mkdir(mode=0o700)
            settings = directory / "backup.env"
            settings.write_text("AGE_RECIPIENT=\nDRIVE_ACCOUNT=\n")
            options = {"FERTILE_BACKUP_REMOTE": "fixture:archive"}
            settings.chmod(0o644)
            with self.assertRaisesRegex(CryptError, "backup environment file needs an owner-only regular file"):
                remote_backup.configured_remote(root, options)
            settings.chmod(0o600)
            with self.assertRaisesRegex(CryptError, "local age recipient is missing"):
                remote_backup.configured_remote(root, options)

    @unittest.skipUnless(RCLONE, "Install rclone")
    def test_unindexed_commit_degrades_status_and_blocks_prune_without_identity(self):
        with tempfile.TemporaryDirectory(prefix="fertile-backup-unindexed-", dir="/tmp") as temporary:
            root = Path(temporary)
            store = root / "remote"
            config = root / "rclone.conf"
            config.write_text("[fixture]\ntype = local\n")
            config.chmod(0o600)
            name = f"fixture:{store}"
            transport = BackupRemote(RCLONE, config, name, "", AgeCipher(root / "absent-age", "fixture"))
            point_id = backup.utc_stamp()
            commit = store / remote_backup.commit_path(point_id)
            commit.parent.mkdir(parents=True)
            # Simulate an unknown, damaged remote object. Status and prune must
            # reject its missing verification record without calling age.
            commit.write_bytes(b"synthetic damaged remote object")
            work = root / "status-work"
            work.mkdir()
            found = remote_backup.inventory(transport, work, root)
            self.assertEqual(found.invalid, {remote_backup.point_key(point_id)})
            heads = remote_backup.verified_heads(transport, found, set())
            state = remote_backup.record_observation(root, name, found, heads, {})
            self.assertIsNone(state["last_point"])
            self.assertTrue(state["degraded"])

            backup.atomic_json(remote_backup.receipt_file(root), {
                "remote_id": remote_backup.reference_id(name), "restored_at": backup.utc_stamp(),
                "point": {"id": point_id},
            })
            work = root / "prune-work"
            work.mkdir()
            with self.assertRaisesRegex(remote_backup.RecoveryError, "prune blocked by invalid recovery points"):
                remote_backup.prune_remote(transport, root, name, work, {})
            self.assertEqual(commit.read_bytes(), b"synthetic damaged remote object")


@unittest.skipUnless(RCLONE and AGE and AGE_KEYGEN, "Install age, age-keygen and rclone")
class EncryptedRecovery(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="fertile-backup-test-", dir="/tmp")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.box = self.root / "box"
        self.store = self.root / "encrypted"
        self.store.mkdir()
        self.config = self.box / "secrets/backup-rclone.conf"
        self.config.parent.mkdir(mode=0o700, parents=True)
        self.remote_name = f"private:{self.store}"
        self.config.write_text("[private]\ntype = local\n")
        self.config.chmod(0o600)
        self.identity = self.root / "temporary-identity.txt"
        self.recipient = self.generate_identity(self.identity)
        self.secret_settings = self.config.parent / "backup.env"
        self.secret_settings.write_text(f"AGE_RECIPIENT={self.recipient}\nDRIVE_ACCOUNT=\n")
        self.secret_settings.chmod(0o600)
        self.data = self.box / "data/replay"
        self.state = self.data / "finance-state"
        self.state.mkdir(parents=True)
        self.catalog = self.data / "catalog"
        self.catalog.mkdir()
        self.marker = "fixture-private-བྱ་"
        self.old = self.catalog / (self.marker + "-deleted.parquet")
        self.old.write_text(self.marker + " deterministic old bytes")
        self.stable = self.catalog / "unchanged.parquet"
        self.stable.write_bytes(b"synthetic unchanged parquet placeholder")
        self.update_queue(1)
        settings = self.box / "config"
        settings.mkdir()
        (settings / "backup.conf").write_text(
            f"FERTILE_BACKUP_REMOTE={self.remote_name}\nFERTILE_BACKUP_RCLONE={RCLONE}\nFERTILE_BACKUP_AGE={AGE}\n"
        )
        self.release = {"fertile": "1" * 40, "components": {"finance": "2" * 40, "web": "3" * 40, "frontend": "4" * 40}}
        release_dir = self.box / "releases" / self.release["fertile"]
        release_dir.mkdir(parents=True)
        (release_dir / "manifest.json").write_text(json.dumps({"format": 1, **self.release}))
        (self.box / "current").symlink_to(release_dir.relative_to(self.box))
        excluded = settings / "credentials"
        excluded.mkdir()
        (excluded / "nested.json").write_text("never back up this synthetic secret")
        env = patch.dict(os.environ, {"PATH": os.environ.get("PATH", os.defpath),
                                      "FERTILE_ROOT": str(self.box), "FERTILE_MARKET_SOURCE": "replay",
                                      "FERTILE_DATA_ROOT": str(self.data)}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def generate_identity(self, path):
        # Generate a new disposable key with the real age CLI for each fixture.
        env = {"PATH": os.defpath, "LC_ALL": "C"}
        subprocess.run([AGE_KEYGEN, "-o", path], env=env, check=True, capture_output=True)
        path.chmod(0o600)
        return subprocess.check_output([AGE_KEYGEN, "-y", path], env=env, text=True).strip()

    def restore_snapshot(self, point, target):
        return self.success("restore", point, "--identity", self.identity, "--snapshot-to", target)

    def invoke_restore(self, point, *args, real_pg=False):
        return self.invoke("restore", point, "--identity", self.identity, *args, real_pg=real_pg)

    def update_queue(self, revision):
        with closing(sqlite3.connect(self.state / "queue.sqlite3")) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS jobs (revision INTEGER)")
            db.execute("INSERT INTO jobs VALUES (?)", (revision,))

    def invoke(self, *args, cut=None, real_pg=False):
        def pg_command(_box, *command, **_kwargs):
            if command[0] == "psql":
                return "t"
            if command[0] == "pg_dump":
                Path(command[command.index("--file") + 1]).write_text(self.marker + " synthetic dump bytes")
                return ""
            raise AssertionError(command[0])
        output, errors = io.StringIO(), io.StringIO()
        status = None
        pg = nullcontext() if real_pg else patch.object(backup.Box, "command", pg_command)
        with (patch.object(sys, "argv", ["backup_remote.py", *map(str, args)]),
              patch.object(backup, "utc_stamp", side_effect=(lambda: cut) if cut else backup.utc_stamp),
              pg, redirect_stdout(output), redirect_stderr(errors)):
            try:
                remote_backup.main()
            except SystemExit as error:
                status = error.code
        return status, output.getvalue().splitlines(), errors.getvalue()

    def success(self, *args, cut=None, real_pg=False):
        status, lines, errors = self.invoke(*args, cut=cut, real_pg=real_pg)
        self.assertIsNone(status, (status, errors))
        return json.loads(lines[0])

    def transport(self):
        return remote_backup.configured_remote(self.box, backup.backup_settings(self.box))

    def read_inventory(self):
        with tempfile.TemporaryDirectory(dir=self.root) as work:
            return remote_backup.inventory(self.transport(), Path(work), self.box)

    def payload_blob(self, point, plaintext):
        directory = self.store / remote_backup.payload_path(point)
        matches = []
        for path in directory.iterdir():
            data = subprocess.check_output([AGE, "--decrypt", "--identity", self.identity, path])
            if data == plaintext:
                matches.append(path)
        self.assertEqual(len(matches), 1, "fixture must identify exactly one encrypted payload")
        return matches[0]

    def corrupt_ciphertext(self, blob):
        data = bytearray(blob.read_bytes())
        data[-1] ^= 1
        blob.write_bytes(data)
        self.assertEqual(blob.stat().st_size, len(data))

    def test_incremental_restore_selects_the_archived_historical_generation(self):
        rel = Path("historical/fred/SYN")
        series = self.catalog / rel
        series.mkdir(parents=True)
        (series / ".lock").touch()
        points = []
        for mode, suffix in (("full", "a"), ("hourly", "b")):
            name = "generation-" + suffix * 32
            generation = series / name
            generation.mkdir()
            (generation / "dataset.json").write_text(json.dumps({
                "schema": 1, "source": "fred", "series_id": "SYN",
            }))
            (generation / "daily.parquet").write_bytes(b"synthetic " + suffix.encode())
            pointer = series / "current"
            pointer.unlink(missing_ok=True)
            pointer.symlink_to(name)
            points.append((self.success(mode)["point"], name, suffix))
        for point, name, suffix in points:
            with self.subTest(point=point):
                snapshot = self.root / point
                self.restore_snapshot(point, snapshot)
                backup.verify(snapshot)
                archived = snapshot / "catalog" / rel
                self.assertEqual(set(p.name for p in archived.iterdir()), {"current.json", name})
                backup.activate_historical_catalog(snapshot / "catalog")
                self.assertEqual(os.readlink(archived / "current"), name)
                self.assertEqual((archived / "current/daily.parquet").read_bytes(),
                                 b"synthetic " + suffix.encode())

    def test_standalone_full_and_hourly_restore_exact_point(self):
        original = self.success("full")["point"]
        self.old.unlink()
        replacement = self.catalog / "new.parquet"
        replacement.write_bytes(b"generated hourly revision 2")
        self.update_queue(2)
        hour = self.success("hourly")["point"]
        replacement.write_bytes(b"generated hourly revision 3")
        latest = self.success("hourly")["point"]
        found = self.read_inventory()
        self.assertEqual([p.id for p in found.chain(latest)], [original, hour, latest])
        self.assertNotIn("catalog/unchanged.parquet", found.points[hour].files)
        self.assertIn("catalog/" + self.old.name, found.points[hour].deleted)
        self.assertFalse(found.points[original].parent)
        for point, expected, revisions in ((original, None, [1]), (hour, b"generated hourly revision 2", [1, 2])):
            with self.subTest(point=point):
                target = self.root / point
                self.restore_snapshot(point, target)
                meta = backup.verify(target)
                self.assertEqual(meta["stamp"], point)
                self.assertEqual(meta["release"], self.release)
                self.assertEqual((target / "catalog/unchanged.parquet").read_bytes(), self.stable.read_bytes())
                new = target / "catalog/new.parquet"
                self.assertEqual(new.read_bytes() if new.exists() else None, expected)
                self.assertEqual((target / "catalog" / self.old.name).exists(), point == original)
                self.assertFalse((target / "config/credentials").exists())
                with closing(sqlite3.connect(target / "finance-state/queue.sqlite3")) as db:
                    self.assertEqual([row[0] for row in db.execute("SELECT revision FROM jobs")], revisions)

    @unittest.skipUnless(TEST_WAL, "Set FERTILE_BACKUP_TEST_WAL to the pinned finance-market-wal binary")
    def test_encrypted_wal_full_and_hourly_restore_gap_and_new_epoch(self):
        # The pinned F1 generator supplies deterministic trades, a correction,
        # a gap, and the reset/status pair from a different epoch. Frame them
        # with the documented F3 sealed WAL v1 format. The real F3 CLI validates
        # and activates each prefix before T2b sees it.
        examples = REPO / "finance/protocol/v1/examples.json"
        events = json.loads(examples.read_bytes())["events"][:6]
        self.assertEqual([event["kind"] for event in events],
                         ["trade", "trade", "correction", "gap", "reset", "status"])
        self.assertNotEqual(events[3]["epoch"], events[4]["epoch"])
        self.assertEqual(events[4]["epoch"], events[5]["epoch"])
        self.assertEqual(events[5]["payload"], {"state": "connected"})
        source, product = events[0]["source"], events[0]["product"]
        policy = {"source": source, "product": product, "license": "fixture.synthetic",
                  "display_live": True, "record_local": True, "derive_non_display": True,
                  "backup_personal_drive": True}

        def seed(root, groups):
            path = root / WAL_ROOT / source / product
            path.mkdir(parents=True)
            segments = []
            position = 1
            for group in groups:
                first = position
                contents = bytearray(b"FINWAL1\n")
                for event in group:
                    body = struct.pack("<QQ", position, 1) + json.dumps(event).encode()
                    length = struct.pack("<I", len(body))
                    contents.extend(length + hashlib.sha256(length + body).digest() + body)
                    position += 1
                name = f"{first:020}"
                segment = path / f"{name}.wal"
                segment.write_bytes(contents)
                segments.append({"id": name, "path": segment.relative_to(root / WAL_ROOT).as_posix(),
                                 "first": str(first), "last": str(position - 1), "bytes": str(len(contents)),
                                 "sha256": hashlib.sha256(contents).hexdigest()})
            manifest = root / "sealed.json"
            manifest.write_text(json.dumps({"access": policy, "wal": {
                "version": 1, "source": source, "product": product,
                "sealed_through": str(position - 1), "segments": segments,
            }}))
            subprocess.run([TEST_WAL, "--data-root", root, "restore", "--manifest", manifest], check=True)

        def wal_json(root, command):
            lines = subprocess.check_output([TEST_WAL, "--data-root", root, command,
                                             "--source", source, "--product", product], text=True)
            return [json.loads(line) for line in lines.splitlines()]

        os.environ.update(FERTILE_BACKUP_WAL_BIN=TEST_WAL, FERTILE_BACKUP_WAL_PRODUCTS=f"{source}/{product}")
        seed(self.data, [events[:2]])
        full = self.success("full")["point"]
        later = self.root / "later-data"
        seed(later, [events[:2], events[2:]])
        (self.data / WAL_ROOT).rename(self.root / "first-wal")
        (later / WAL_ROOT).rename(self.data / WAL_ROOT)
        hourly = self.success("hourly")["point"]

        inventory = self.read_inventory()
        self.assertEqual([point.id for point in inventory.chain(hourly)], [full, hourly])
        segment_prefix = f"wal/segments/{source}/{product}/"
        self.assertEqual(
            [path for path in inventory.points[hourly].files if path.startswith(segment_prefix)],
            [f"{segment_prefix}{3:020}.wal"],
        )
        for point, cutoff in ((full, 2), (hourly, 6)):
            with self.subTest(cutoff=cutoff):
                archive = self.root / point
                self.restore_snapshot(point, archive)
                expected_watermark = {source: {product: str(cutoff)}}
                self.assertEqual(backup.verify(archive)["wal"], expected_watermark)
                target = self.root / f"recovered-{cutoff}"
                target.mkdir()
                self.assertEqual(activate_wal(TEST_WAL, target, archive / "wal"), expected_watermark)
                self.assertEqual(wal_json(target, "watermarks")[0]["local_durable"], str(cutoff))
                rows = wal_json(target, "read")
                self.assertEqual([row["position"] for row in rows], [str(i) for i in range(1, cutoff + 1)])
                self.assertEqual([row["event"] for row in rows], events[:cutoff])

    @unittest.skipUnless(TEST_POSTGRES, "Set FERTILE_TEST_POSTGRES=1 for the isolated PG17 drill")
    def test_postgres_and_sqlite_restore_into_empty_targets(self):
        pg_data = self.root / "pg"
        pg_socket = self.root / "socket"
        pg_socket.mkdir()

        def command(*args):
            return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT)

        command("initdb", "-D", pg_data, "--no-locale", "--auth=trust")
        log = self.root / "postgres.log"
        try:
            command("pg_ctl", "-D", pg_data, "-l", log, "-w", "start",
                    "-o", f"-c listen_addresses='' -c unix_socket_directories='{pg_socket}'")
        except subprocess.CalledProcessError:
            self.fail(log.read_text())
        self.addCleanup(command, "pg_ctl", "-D", pg_data, "-w", "stop", "-m", "immediate")
        os.environ.update(PGHOST=str(pg_socket), PGDATABASE="web_fixture")
        command("createdb", "--maintenance-db=postgres", "web_fixture")
        command("psql", "-Xqc", "CREATE TABLE fixture (amount numeric(24,8)); "
                "INSERT INTO fixture VALUES (1234567890123456.00000001)")
        full = self.success("full", real_pg=True)["point"]
        command("psql", "-Xqc", "INSERT INTO fixture VALUES (0.00000002)")
        self.update_queue(2)
        hour = self.success("hourly", real_pg=True)["point"]
        for point, name, amounts, count in (
                (full, "daily_fixture", ["1234567890123456.00000001"], 1),
                (hour, "hourly_fixture", ["0.00000002", "1234567890123456.00000001"], 2)):
            with self.subTest(point=point):
                data = self.root / name
                self.assertFalse(data.exists())
                status, output, _ = self.invoke_restore(point, "--target-data-root", data,
                                                        "--target-database", name, real_pg=True)
                self.assertIsNone(status)
                self.assertTrue(any(line.startswith("Restored:") for line in output))
                self.assertEqual(command("psql", "-XAt", "--dbname", name, "-c",
                                         "SELECT amount FROM fixture ORDER BY amount").splitlines(), amounts)
                with closing(sqlite3.connect(data / "finance-state/queue.sqlite3")) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone(), (count,))
                self.assertEqual(json.loads(remote_backup.receipt_file(self.box).read_text())["point"]["id"], point)

    def test_remote_contains_ciphertext_names_and_bytes(self):
        point = self.success("full")["point"]
        encrypted = list(self.store.rglob("*"))
        self.assertTrue(any(path.is_file() for path in encrypted))
        plaintext_values = (self.marker, point, "manifest", "commits", "objects", "snapshot.json", "postgres.dump",
                            "finance-state", "unchanged.parquet", self.stable.read_text(), self.recipient)
        for path in encrypted:
            relative = path.relative_to(self.store).as_posix()
            for plaintext in plaintext_values:
                self.assertNotIn(plaintext, relative)
            if path.is_file():
                data = path.read_bytes()
                self.assertTrue(data.startswith(b"age-encryption.org/v1\n"))
                for plaintext in plaintext_values:
                    self.assertNotIn(plaintext.encode(), data)
        self.assertIn(Path(remote_backup.commit_path(point)).name, self.transport().list_files(remote_backup.COMMITS))

    def test_box_can_publish_and_check_with_recipient_only(self):
        self.identity.unlink()
        full = self.success("full")["point"]
        hour = self.success("hourly")["point"]
        self.assertEqual([point.id for point in self.read_inventory().chain(hour)], [full, hour])
        self.assertEqual(self.success("status")["last_recoverable_point"], hour)
        self.assertEqual(set(self.config.parent.iterdir()), {self.config, self.secret_settings})
        encrypted = self.store / remote_backup.commit_path(full)
        result = subprocess.run([AGE, "--decrypt", encrypted], stdin=subprocess.DEVNULL, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")

    def test_restore_requires_temporary_matching_identity(self):
        full = self.success("full")["point"]
        target = self.root / "identity-required"
        status, _, errors = self.invoke("restore", full, "--snapshot-to", target)
        self.assertEqual(status, 2)
        self.assertIn("--identity", errors)
        self.assertFalse(target.exists())
        other_identity = self.root / "other-identity"
        self.generate_identity(other_identity)
        for identity, diagnostic in ((self.root / "missing-identity", "key_missing"),
                                     (other_identity, "chain is broken")):
            with self.subTest(identity=identity.name):
                status, _, _ = self.invoke("restore", full, "--identity", identity, "--snapshot-to", target)
                self.assertIn(diagnostic, status or "")
                self.assertFalse(target.exists())
        status, _, _ = self.invoke("restore", full, "--identity", self.config.parent / "permanent-identity",
                                   "--snapshot-to", target)
        self.assertIn("outside secrets", status)
        self.assertFalse(target.exists())
        self.assertEqual(self.restore_snapshot(full, target)["point"], full)
        self.assertEqual(backup.verify(target)["stamp"], full)
        self.assertEqual(set(self.config.parent.iterdir()), {self.config, self.secret_settings})

    def test_restore_rejects_identity_inside_runtime_root_even_via_alias(self):
        point = self.success("full")["point"]
        targets = (self.box / "config", self.data, self.box / "run")
        alias = self.root / "config-alias"
        alias.symlink_to(targets[0], target_is_directory=True)
        for directory in targets:
            identity = directory / "temporary-identity.txt"
            shutil.copyfile(self.identity, identity)
            identity.chmod(0o600)
        for directory in (*targets, alias):
            with self.subTest(directory=directory.name):
                target = self.root / "must-remain-absent"
                status, _, _ = self.invoke("restore", point, "--identity", directory / "temporary-identity.txt",
                                           "--snapshot-to", target)
                self.assertIn("runtime root", status or "")
                self.assertFalse(target.exists())

    def test_restore_rejects_identity_inside_external_backup_inputs(self):
        point = self.success("full")["point"]
        data = self.root / "mounted-data"
        catalog = self.root / "mounted-catalog"
        research = data / "research"
        inputs = (
            ("finance-state", data / "finance-state", "temporary-identity.txt"),
            ("catalog", catalog, "temporary-identity.parquet"),
            ("research", research, "temporary-identity.parquet"),
        )
        for kind, directory, filename in inputs:
            directory.mkdir(parents=True)
            identity = directory / filename
            shutil.copyfile(self.identity, identity)
            identity.chmod(0o600)
            for remote in (False, True):
                self.assertIn(Path(filename), backup.payload_files(directory, kind, remote=remote))

        alias = self.root / "data-alias"
        alias.symlink_to(data, target_is_directory=True)
        (self.box / "config/runtime.env").write_text(
            f"FERTILE_DATA_ROOT={alias}\nFERTILE_RESEARCH_ROOT={research}\n"
        )
        with (self.box / "config/backup.conf").open("a") as out:
            out.write(f"FERTILE_BACKUP_CATALOG={catalog}\n")
        identities = [directory / filename for _, directory, filename in inputs]
        identities.append(alias / "finance-state/temporary-identity.txt")
        linked_identity = self.root / "linked-identity"
        os.link(identities[0], linked_identity)
        with patch.dict(os.environ):
            del os.environ["FERTILE_DATA_ROOT"]
            for index, identity in enumerate(identities):
                with self.subTest(identity=identity.parent.name):
                    target = self.root / f"unsafe-identity-target-{index}"
                    status, _, _ = self.invoke("restore", point, "--identity", identity, "--snapshot-to", target)
                    self.assertIn("backup input directories", status or "")
                    self.assertFalse(target.exists())
            target = self.root / "linked-identity-target"
            status, _, _ = self.invoke("restore", point, "--identity", linked_identity, "--snapshot-to", target)
            self.assertIn("single filesystem link", status or "")
            self.assertFalse(target.exists())
            self.assertEqual(self.restore_snapshot(point, self.root / "safe-identity-target")["point"], point)

    def test_exact_and_latest_restore_without_local_ledger(self):
        full = self.success("full")["point"]
        self.update_queue(2)
        hour = self.success("hourly")["point"]
        fresh = self.root / "fresh-box"
        fresh.mkdir()
        for name in ("config", "secrets"):
            shutil.copytree(self.box / name, fresh / name)
        self.assertFalse((fresh / "run").exists())
        with patch.dict(os.environ, {"FERTILE_ROOT": str(fresh)}):
            for selection, point, count in ((full, full, 1), ("latest", hour, 2)):
                with self.subTest(selection=selection):
                    target = self.root / f"fresh-{selection}"
                    result = self.restore_snapshot(selection, target)
                    self.assertEqual(result["point"], point)
                    self.assertFalse(result["publication_verified"])
                    self.assertEqual(backup.verify(target)["stamp"], point)
                    with closing(sqlite3.connect(target / "finance-state/queue.sqlite3")) as db:
                        self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone(), (count,))
        self.assertEqual(set((fresh / "secrets").iterdir()),
                         {fresh / "secrets/backup-rclone.conf", fresh / "secrets/backup.env"})

    def test_restore_rejects_reencrypted_manifest_and_latest_uses_trusted_point(self):
        trusted = self.success("full")["point"]
        replaced = self.success("full")["point"]
        commit = self.store / remote_backup.commit_path(replaced)
        original = commit.read_bytes()
        manifest = subprocess.check_output([AGE, "--decrypt", "--identity", self.identity, commit])
        # Re-encrypt an ordinary synthetic manifest as an independent writer
        # could. It decrypts and describes the same valid payload.
        replacement = subprocess.check_output([AGE, "--encrypt", "--recipient", self.recipient], input=manifest)
        self.assertNotEqual(replacement, original)
        self.assertEqual(subprocess.check_output([AGE, "--decrypt", "--identity", self.identity], input=replacement),
                         manifest)
        commit.write_bytes(replacement)
        snapshot = self.root / "rejected-snapshot"
        status, _, _ = self.invoke_restore(replaced, "--snapshot-to", snapshot)
        self.assertIn("publication record", status or "")
        self.assertFalse(snapshot.exists())

        target = self.root / "isolated-db-data"
        flags = ("--target-data-root", target, "--target-database", "isolated_fixture")
        with patch.object(remote_backup, "restore_session") as enter_restore:
            status, _, _ = self.invoke_restore(replaced, *flags)
            self.assertIn("publication record", status or "")
            enter_restore.assert_not_called()
        self.assertFalse(target.exists())

        with (patch.object(remote_backup, "verify_restore", return_value={}) as inspect,
              patch.object(remote_backup, "restore") as import_snapshot):
            status, _, _ = self.invoke_restore("latest", *flags)
            self.assertIsNone(status)
            self.assertEqual(inspect.call_args.args[1].name, trusted)
            self.assertEqual(import_snapshot.call_args.args[1].name, trusted)

    def test_formal_restore_requires_trusted_publication_journal_after_disk_loss(self):
        full = self.success("full")["point"]
        point = self.success("hourly")["point"]
        journal = remote_backup.journal_dir(self.box, self.transport())
        fresh = self.root / "replacement-box"
        fresh.mkdir()
        for name in ("config", "secrets"):
            shutil.copytree(self.box / name, fresh / name)
        target = self.root / "isolated-db-data"
        flags = ("--target-data-root", target, "--target-database", "isolated_fixture")
        with patch.dict(os.environ, {"FERTILE_ROOT": str(fresh), "FERTILE_DATA_ROOT": str(fresh / "data/replay")}):
            with patch.object(remote_backup, "restore_session") as enter_restore:
                for selection in (point, "latest"):
                    with self.subTest(selection=selection):
                        status, _, _ = self.invoke_restore(selection, *flags)
                        self.assertIn("publication record", status or "")
                enter_restore.assert_not_called()
            self.assertFalse(target.exists())

            copied = fresh / journal.relative_to(self.box)
            shutil.copytree(journal, copied)
            missing_parent = copied / (remote_backup.point_key(full) + ".json")
            saved_parent = missing_parent.read_bytes()
            missing_parent.unlink()
            with patch.object(remote_backup, "restore_session") as enter_restore:
                status, _, _ = self.invoke_restore(point, *flags)
                self.assertIn("publication record", status or "")
                enter_restore.assert_not_called()
            missing_parent.write_bytes(saved_parent)
            missing_parent.chmod(0o600)
            with (patch.object(remote_backup, "verify_restore", return_value={}),
                  patch.object(remote_backup, "restore") as import_snapshot):
                status, _, _ = self.invoke_restore(point, *flags)
                self.assertIsNone(status)
                self.assertEqual(import_snapshot.call_args.args[1].name, point)
            (copied / (remote_backup.point_key(point) + ".json")).unlink()
            result = self.restore_snapshot("latest", self.root / "only-trusted-parent")
            self.assertEqual(result["point"], full)
            self.assertTrue(result["publication_verified"])

    def test_disaster_watermark_requires_an_independent_copy_of_the_complete_chain(self):
        now = datetime.now(UTC)
        full = self.success("full", cut=(now - timedelta(hours=2)).strftime(backup.STAMP))["point"]
        published = self.success("hourly", cut=(now - timedelta(minutes=1)).strftime(backup.STAMP))
        hourly = published["point"]
        self.assertEqual(published["last_recoverable_point"], hourly)
        self.assertFalse(published["alert"])
        self.assertTrue(published.get("disaster_alert", False), "a fresh upload with no independent copy is a disaster risk")
        self.assertEqual(published["last_recoverable_scope"], "local_journal")
        self.assertIsNone(published["last_disaster_recoverable_point"])

        original = remote_backup.journal_dir(self.box, self.transport())
        copy = self.root / "independent-journal" / original.name
        copy.mkdir(mode=0o700, parents=True)
        copy.parent.chmod(0o700)
        full_record = remote_backup.point_key(full) + ".json"
        hourly_record = remote_backup.point_key(hourly) + ".json"
        shutil.copy2(original / hourly_record, copy)
        with patch.dict(os.environ, {"FERTILE_BACKUP_JOURNAL_COPY": str(copy.parent)}):
            # A complete copy living on the deployment filesystem cannot qualify.
            shutil.copy2(original / full_record, copy)
            self.assertIsNone(self.success("status")["last_disaster_recoverable_point"])
            (copy / full_record).unlink()
            # All test fixtures live in /tmp. Substitute only the volume check.
            with patch.object(remote_backup, "separate_filesystem", return_value=True):
                self.assertIsNone(self.success("status")["last_disaster_recoverable_point"])
                (copy / hourly_record).unlink()
                shutil.copy2(original / full_record, copy)
                observed = self.success("status")
                self.assertEqual(observed["last_recoverable_point"], hourly)
                self.assertEqual(observed["last_disaster_recoverable_point"], full)
                self.assertEqual(observed["last_disaster_recoverable_at"], remote_backup.iso_point(full))
                self.assertGreater(observed["disaster_age_seconds"], 3600)
                self.assertTrue(observed["disaster_alert"])

                fresh = self.root / "disaster-replacement"
                fresh.mkdir()
                for name in ("config", "secrets"):
                    shutil.copytree(self.box / name, fresh / name)
                shutil.copytree(copy, fresh / original.relative_to(self.box))
                with (patch.dict(os.environ, {"FERTILE_ROOT": str(fresh), "FERTILE_DATA_ROOT": str(fresh / "data")}),
                      patch.object(remote_backup, "verify_restore", return_value={}),
                      patch.object(remote_backup, "restore") as import_snapshot):
                    status, _, _ = self.invoke_restore("latest", "--target-data-root", self.root / "empty-disaster-data",
                                                       "--target-database", "disaster_fixture")
                    self.assertIsNone(status)
                    self.assertEqual(import_snapshot.call_args.args[1].name, observed["last_disaster_recoverable_point"])

                shutil.copy2(original / hourly_record, copy)
                self.assertEqual(self.success("status", "--cached")["last_disaster_recoverable_point"], full)
                observed = self.success("status")
                self.assertEqual(observed["last_disaster_recoverable_point"], hourly)
                self.assertIsNotNone(observed["disaster_verified_at"])
                self.assertFalse(observed["disaster_alert"])

                config = self.config.read_bytes()
                self.config.write_bytes(config + b"description = another fixture profile\n")
                self.assertIsNone(self.success("status", "--cached")["last_disaster_recoverable_point"])
                self.config.write_bytes(config)
                (copy / full_record).write_text("{}")
                cached = self.success("status", "--cached")
                self.assertIsNone(cached["last_disaster_recoverable_point"])
                self.assertTrue(cached["disaster_alert"])
                self.assertIsNone(self.success("status")["last_disaster_recoverable_point"])

                shutil.copy2(original / full_record, copy)
                self.assertEqual(self.success("status")["last_disaster_recoverable_point"], hourly)
                self.transport().delete(remote_backup.commit_path(hourly))
                self.success("hourly")
                self.assertIsNone(self.success("status", "--cached")["last_disaster_recoverable_point"])
                self.assertEqual(self.success("status")["last_disaster_recoverable_point"], full)

    def test_upload_failure_never_advances_remote_commit_or_cached_point(self):
        full = self.success("full")["point"]
        def fail_after_upload(transport, source, destination):
            original(transport, source, destination)
            raise CryptError("remote_error", "synthetic transfer interrupted")
        original = BackupRemote.upload_tree
        self.update_queue(2)
        with patch.object(BackupRemote, "upload_tree", fail_after_upload):
            status, _, _ = self.invoke("hourly")
        self.assertIn("remote_error", status)
        self.assertEqual(self.success("status", "--cached")["last_recoverable_point"], full)
        self.assertEqual(self.success("status")["last_recoverable_point"], full)
        self.assertEqual(set(self.transport().list_files(remote_backup.COMMITS)), {Path(remote_backup.commit_path(full)).name})
        self.assertEqual(len(self.read_inventory().objects), 2)
        self.assertNotEqual(self.success("hourly")["point"], full)

    def test_payload_readback_corruption_never_publishes_point(self):
        full = self.success("full")["point"]
        original = BackupRemote.upload_tree

        def corrupt_after_upload(transport, source, destination):
            original(transport, source, destination)
            self.corrupt_ciphertext(next((self.store / destination).iterdir()))

        with patch.object(BackupRemote, "upload_tree", corrupt_after_upload):
            self.assertIsNotNone(self.invoke("hourly")[0])
        self.assertEqual(set(self.transport().list_files(remote_backup.COMMITS)),
                         {Path(remote_backup.commit_path(full)).name})
        self.assertEqual(self.success("status", "--cached")["last_recoverable_point"], full)
        self.assertEqual(self.success("status")["last_recoverable_point"], full)

    def test_commit_failure_and_response_lost_after_commit(self):
        full = self.success("full")["point"]
        with patch.object(BackupRemote, "upload", side_effect=CryptError("remote_error", "synthetic commit failed")):
            self.assertIn("remote_error", self.invoke("hourly")[0])
        self.assertEqual(self.success("status")["last_recoverable_point"], full)
        original = BackupRemote.upload
        def write_then_lose_response(transport, source, destination):
            original(transport, source, destination)
            raise CryptError("remote_error", "synthetic lost response")
        with patch.object(BackupRemote, "upload", write_then_lose_response):
            hour = self.success("hourly")["point"]
        self.assertEqual(self.success("status")["last_recoverable_point"], hour)

    def test_broken_parent_and_missing_object_fall_back(self):
        full = self.success("full")["point"]
        first = self.success("hourly")["point"]
        second = self.success("hourly")["point"]
        transport = self.transport()
        transport.delete(remote_backup.commit_path(first))
        state = self.success("status")
        self.assertEqual(state["last_recoverable_point"], full)
        self.assertTrue(state["degraded"])
        self.assertTrue(state["alert"])
        target = self.root / "must-remain-absent"
        status, _, _ = self.invoke_restore(second, "--snapshot-to", target)
        self.assertIn("chain is broken", status)
        self.assertFalse(target.exists())
        full_object = next(iter(transport.list_files(remote_backup.payload_path(full))))
        transport.delete(f"{remote_backup.payload_path(full)}/{full_object}")
        self.assertIsNone(self.success("status")["last_recoverable_at"])

    def test_ciphertext_corruption_aborts_restore_without_publishing_target(self):
        full = self.success("full")["point"]
        self.corrupt_ciphertext(self.payload_blob(full, self.stable.read_bytes()))
        target = self.root / "incomplete"
        self.assertIsNotNone(self.invoke_restore(full, "--snapshot-to", target)[0])
        self.assertFalse(target.exists())

    def test_unrelated_corrupt_commit_does_not_block_exact_full_restore(self):
        old_full = self.success("full")["point"]
        new_full = self.success("full")["point"]
        listed = self.transport().list_files(remote_backup.COMMITS)
        commit = self.store / remote_backup.commit_path(new_full)
        self.corrupt_ciphertext(commit)
        self.assertEqual(self.transport().list_files(remote_backup.COMMITS), listed)
        with self.assertRaises(subprocess.CalledProcessError):
            subprocess.check_output([AGE, "--decrypt", "--identity", self.identity, commit],
                                    stderr=subprocess.DEVNULL)

        target = self.root / "healthy-full"
        self.assertEqual(self.restore_snapshot(old_full, target)["point"], old_full)
        self.assertEqual(backup.verify(target)["stamp"], old_full)
        self.assertEqual((target / "catalog/unchanged.parquet").read_bytes(), self.stable.read_bytes())
        state = self.success("status")
        self.assertEqual(state["last_recoverable_point"], old_full)
        self.assertTrue(state["degraded"])

    def test_live_status_and_latest_restore_skip_equal_length_corruption_and_descendants(self):
        full = self.success("full")["point"]
        healthy_hour = self.success("hourly")["point"]
        bad_payload = self.catalog / "later-corrupt.parquet"
        bad_payload.write_bytes(b"c" * 32768)
        bad_hour = self.success("hourly")["point"]
        descendant = self.success("hourly")["point"]
        self.assertEqual([p.id for p in self.read_inventory().chain(descendant)],
                         [full, healthy_hour, bad_hour, descendant])
        listing = self.transport().list_files(remote_backup.payload_path(bad_hour))
        self.corrupt_ciphertext(self.payload_blob(bad_hour, bad_payload.read_bytes()))
        self.assertEqual(self.transport().list_files(remote_backup.payload_path(bad_hour)), listing)

        self.assertEqual(self.success("status", "--cached")["last_recoverable_point"], descendant)
        with self.subTest("latest before status refresh"):
            target = self.root / "latest-healthy"
            self.assertEqual(self.restore_snapshot("latest", target)["point"], healthy_hour)
            self.assertEqual(backup.verify(target)["stamp"], healthy_hour)
            self.assertFalse((target / "catalog/later-corrupt.parquet").exists())

        with self.subTest("live status"):
            state = self.success("status")
            self.assertEqual(state["last_recoverable_point"], healthy_hour)
            self.assertEqual(state["last_hourly_at"], remote_backup.iso_point(healthy_hour))
            self.assertTrue(state["degraded"])
            self.assertTrue(state["alert"])
            self.assertEqual(self.success("status", "--cached")["last_recoverable_point"], healthy_hour)

        with self.subTest("explicit point"):
            exact = self.root / "explicit-corrupt"
            self.assertIsNotNone(self.invoke_restore(descendant, "--snapshot-to", exact)[0])
            self.assertFalse(exact.exists())

    def test_hourly_clears_cached_points_when_remote_archive_is_empty(self):
        full = self.success("full")["point"]
        hour = self.success("hourly")["point"]
        self.assertEqual(self.success("status", "--cached")["last_recoverable_point"], hour)
        transport = self.transport()
        transport.purge(remote_backup.COMMITS)
        transport.purge(remote_backup.OBJECTS)

        self.assertIn("hourly backup requires a verified full recovery point", self.invoke("hourly")[0])
        state = self.success("status", "--cached")
        self.assertIsNone(state["last_recoverable_point"])
        self.assertIsNone(state["last_full_at"])
        self.assertIsNone(state["last_hourly_at"])
        self.assertTrue(state["degraded"])
        self.assertTrue(state["alert"])
        self.assertNotEqual(self.success("full")["point"], full)

    def test_hourly_removes_known_invalid_full_from_cached_schedule_markers(self):
        full = self.success("full")["point"]
        transport = self.transport()
        object_name = next(iter(transport.list_files(remote_backup.payload_path(full))))
        transport.delete(f"{remote_backup.payload_path(full)}/{object_name}")

        self.assertIn("hourly backup requires a verified full recovery point", self.invoke("hourly")[0])
        state = self.success("status", "--cached")
        self.assertIsNone(state["last_recoverable_point"])
        self.assertIsNone(state["last_full_at"])
        self.assertTrue(state["degraded"])
        self.assertTrue(state["alert"])

    def test_hourly_uses_older_full_when_newest_full_has_corrupt_ciphertext(self):
        good = self.success("full")["point"]
        later_payload = self.catalog / "later-full.parquet"
        later_payload.write_bytes(b"f" * 32768)
        bad = self.success("full")["point"]
        self.corrupt_ciphertext(self.payload_blob(bad, later_payload.read_bytes()))
        self.assertEqual(self.success("status", "--cached")["last_recoverable_point"], bad)

        state = self.success("hourly")
        hour = state["point"]
        self.assertEqual(state["last_recoverable_point"], hour)
        self.assertEqual(state["last_full_at"], remote_backup.iso_point(good))
        self.assertTrue(state["degraded"])
        self.assertEqual([point.id for point in self.read_inventory().chain(hour)], [good, hour])
        target = self.root / "hour-from-good-full"
        self.restore_snapshot(hour, target)
        self.assertEqual((target / "catalog/later-full.parquet").read_bytes(), later_payload.read_bytes())

    def test_hourly_listing_outage_preserves_last_verified_point_with_alert(self):
        full = self.success("full")["point"]
        with patch.object(BackupRemote, "list_files", side_effect=CryptError("remote_error", "synthetic listing outage")):
            self.assertIn("remote_error", self.invoke("hourly")[0])
        state = self.success("status", "--cached")
        self.assertEqual(state["last_recoverable_point"], full)
        self.assertEqual(state["last_full_at"], remote_backup.iso_point(full))
        self.assertIsNone(state["last_hourly_at"])
        self.assertTrue(state["degraded"])
        self.assertTrue(state["alert"])
        self.assertFalse(self.success("hourly")["degraded"])

    def test_payload_read_outage_preserves_last_verified_point_with_alert(self):
        full = self.success("full")["point"]
        for action in ("status", "hourly"):
            with self.subTest(action=action):
                self.assertFalse(self.success("status")["degraded"])
                with patch.object(BackupRemote, "object_hashes",
                                  side_effect=CryptError("remote_error", "synthetic object read outage")):
                    code, lines, _ = self.invoke(action)
                self.assertIn("remote_error", code)
                cached = self.success("status", "--cached")
                self.assertEqual(cached["last_recoverable_point"], full)
                self.assertEqual(cached["last_full_at"], remote_backup.iso_point(full))
                self.assertTrue(cached["degraded"])
                self.assertTrue(cached["alert"])
                if action == "status":
                    self.assertEqual(json.loads(lines[0])["last_recoverable_point"], full)

    def test_missing_keys_and_capacity_fail_with_no_commit(self):
        full = self.success("full")["point"]
        with patch("backup_crypt.shutil.disk_usage", return_value=SimpleNamespace(free=0)):
            self.assertIn("capacity", self.invoke("hourly")[0])
        self.assertEqual(self.success("status")["last_recoverable_point"], full)
        self.config.unlink()
        code, lines, _ = self.invoke("status")
        self.assertIn("key_missing", code)
        state = json.loads(lines[0])
        self.assertEqual(state["last_recoverable_point"], full)
        self.assertTrue(state["alert"])

    def test_backup_recipient_cannot_be_set_in_process_environment(self):
        self.secret_settings.unlink()
        with patch.dict(os.environ, {"AGE_RECIPIENT": self.recipient}):
            code, _, _ = self.invoke("full")
        self.assertIn("key_missing", code)
        self.assertFalse(any(path.is_file() for path in self.store.rglob("*")))

    def test_wrong_recipient_cannot_publish_to_bound_remote(self):
        full = self.success("full")["point"]
        cached = remote_backup.state_path(self.box).read_bytes()
        before = {path: path.read_bytes() if path.is_file() else None for path in self.store.rglob("*")}
        other = self.generate_identity(self.root / "other-publisher-identity")
        self.secret_settings.write_text(f"AGE_RECIPIENT={other}\nDRIVE_ACCOUNT=\n")
        for action in ("full", "hourly"):
            with self.subTest(action=action):
                code, _, _ = self.invoke(action)
                self.assertIn("remote recipient binding differs", code or "")
                self.assertEqual(remote_backup.state_path(self.box).read_bytes(), cached)
                self.assertEqual(self.success("status", "--cached")["last_recoverable_point"], full)

        fresh = self.root / "other-box"
        shutil.copytree(self.box, fresh, symlinks=True, ignore=shutil.ignore_patterns("run", "backups"))
        with patch.dict(os.environ, {"FERTILE_ROOT": str(fresh), "FERTILE_DATA_ROOT": str(fresh / "data/replay")}):
            code, _, _ = self.invoke("full")
            self.assertIn("remote recipient binding differs", code or "")
        self.assertFalse(remote_backup.state_path(fresh).exists())
        self.assertEqual({path: path.read_bytes() if path.is_file() else None for path in self.store.rglob("*")}, before)

    def test_full_refuses_nonempty_unbound_remote(self):
        self.success("full")
        shutil.rmtree(self.store / remote_backup.RECIPIENT_BINDING)
        cached = remote_backup.state_path(self.box).read_bytes()
        before = {path: path.read_bytes() for path in self.store.rglob("*") if path.is_file()}
        code, _, _ = self.invoke("full")
        self.assertIn("nonempty backup remote has no recipient binding", code or "")
        self.assertFalse((self.store / remote_backup.RECIPIENT_BINDING).exists())
        self.assertEqual(remote_backup.state_path(self.box).read_bytes(), cached)
        self.assertEqual({path: path.read_bytes() for path in self.store.rglob("*") if path.is_file()}, before)

    def test_hourly_rebuilds_corrupt_local_status(self):
        self.success("full")
        remote_backup.state_path(self.box).write_text("{")
        self.assertTrue(self.success("status", "--cached")["alert"])
        hour = self.success("hourly")["point"]
        state = self.success("status", "--cached")
        self.assertEqual(state["last_recoverable_point"], hour)
        self.assertFalse(state["degraded"])

    def test_capacity_uses_ciphertext_size(self):
        with patch("backup_crypt.shutil.disk_usage", return_value=SimpleNamespace(free=1)):
            self.assertIn("capacity", self.invoke("full")[0])
        self.assertEqual(self.transport().list_files(remote_backup.COMMITS), {})
        for length in (0, 1, 65536, 65537):
            (self.catalog / f"length-{length}.parquet").write_bytes(b"x" * length)
        with patch.object(BackupRemote, "capacity", autospec=True, side_effect=BackupRemote.capacity) as capacity:
            self.success("full")
        capacity.assert_called_once()
        required = capacity.call_args.args[1]
        self.assertEqual(required, sum(path.stat().st_size for path in self.store.rglob("*") if path.is_file()))

    def test_retention_expires_hour_without_invalidating_new_full(self):
        now = datetime.now(UTC)
        with patch.dict(os.environ, {"FERTILE_BACKUP_DAYS": "1", "FERTILE_BACKUP_WEEKS": "0"}):
            old = self.success("full", cut=(now - timedelta(hours=26)).strftime(backup.STAMP))["point"]
            self.success("hourly", cut=(now - timedelta(hours=25)).strftime(backup.STAMP))
            proof = {"remote_id": remote_backup.reference_id(self.remote_name),
                     "restored_at": backup.utc_stamp(),
                     "point": self.read_inventory().points[old].reference()}
            backup.atomic_json(remote_backup.receipt_file(self.box), proof)
            current = self.success("full")["point"]
            cache = remote_backup.read_state(self.box, self.remote_name)
            self.assertEqual(cache["coverage"]["full"], current)
            self.assertFalse(cache.get("hourly"))
            self.assertNotIn("hourly_parents", cache["coverage"])
            self.assertEqual(self.success("status")["coverage_status"], "verified")

    def test_prune_guards_recent_restore_and_preserves_chain(self):
        now = datetime.now(UTC)
        week = now - timedelta(days=35 + now.weekday())
        ids = []
        for offset in (0, 1, 7, 14, 21, 28, 29, 30, 31, 32, 33, 34):
            ids.append(self.success("full", cut=(week + timedelta(days=offset)).strftime(backup.STAMP))["point"])
        hour = self.success("hourly")["point"]
        self.assertIn("successful isolated restore", self.invoke("prune")[0])
        found = self.read_inventory()
        proof = {"remote_id": remote_backup.reference_id(self.remote_name),
                 "restored_at": (now - timedelta(days=8)).strftime(backup.STAMP),
                 "point": found.points[hour].reference()}
        backup.atomic_json(remote_backup.receipt_file(self.box), proof)
        self.assertIn("successful isolated restore", self.invoke("prune")[0])
        self.assertEqual(self.read_inventory().points.keys(), found.points.keys())
        proof["restored_at"] = backup.utc_stamp()
        backup.atomic_json(remote_backup.receipt_file(self.box), proof)
        with patch("backup_crypt.AgeCipher.decrypt", side_effect=AssertionError("prune tried to decrypt")):
            result = self.success("prune")
        self.assertEqual(result, {"pruned": 2, "retained": 11})
        remaining = self.read_inventory()
        # 7 daily fulls are in the newest week. Three older ISO weeks
        # contribute one full each; the oldest week drops both its fulls.
        self.assertEqual(remaining.points.keys(), {*ids[2:], hour})
        self.assertEqual([p.id for p in remaining.chain(hour)], [ids[-1], hour])
        self.restore_snapshot(hour, self.root / "after-prune")

    def test_prune_keeps_the_latest_chain_with_independent_publication_records(self):
        now = datetime.now(UTC)
        old_full = self.success("full", cut=(now - timedelta(days=3)).strftime(backup.STAMP))["point"]
        old_hour = self.success("hourly", cut=(now - timedelta(days=2, hours=23)).strftime(backup.STAMP))["point"]
        original = remote_backup.journal_dir(self.box, self.transport())
        copy = self.root / "independent-journal" / original.name
        shutil.copytree(original, copy)
        copy.parent.chmod(0o700)
        latest = self.success("full")["point"]
        found = self.read_inventory()
        self.assertEqual(remote_backup.keep_points(found, 1, 0, latest), {latest})
        backup.atomic_json(remote_backup.receipt_file(self.box), {
            "remote_id": remote_backup.reference_id(self.remote_name),
            "restored_at": backup.utc_stamp(),
            "point": found.points[latest].reference(),
        })
        with (patch.dict(os.environ, {"FERTILE_BACKUP_JOURNAL_COPY": str(copy.parent),
                                      "FERTILE_BACKUP_DAYS": "1", "FERTILE_BACKUP_WEEKS": "0"}),
              patch.object(remote_backup, "separate_filesystem", return_value=True)):
            self.assertEqual(self.success("prune"), {"pruned": 0, "retained": 3})
        self.assertEqual(self.read_inventory().points.keys(), {old_full, old_hour, latest})

    def test_prune_preserves_only_healthy_full_when_recently_restored_full_is_corrupt(self):
        now = datetime.now(UTC)
        old = self.success("full", cut=(now - timedelta(days=1)).strftime(backup.STAMP))["point"]
        payload = self.catalog / "newest-full.parquet"
        payload.write_bytes(b"r" * 32768)
        recent = self.success("full", cut=now.strftime(backup.STAMP))["point"]
        found = self.read_inventory()
        self.assertEqual(remote_backup.keep_points(found, 1, 0, recent), {recent})
        backup.atomic_json(remote_backup.receipt_file(self.box), {
            "remote_id": remote_backup.reference_id(self.remote_name),
            "restored_at": backup.utc_stamp(),
            "point": found.points[recent].reference(),
        })

        transport = self.transport()
        commits = transport.list_files(remote_backup.COMMITS)
        objects = transport.list_files(remote_backup.OBJECTS)
        self.corrupt_ciphertext(self.payload_blob(recent, payload.read_bytes()))
        self.assertEqual(transport.list_files(remote_backup.COMMITS), commits)
        self.assertEqual(transport.list_files(remote_backup.OBJECTS), objects)
        self.assertEqual(self.success("status")["last_recoverable_point"], old)

        with (patch.dict(os.environ, {"FERTILE_BACKUP_DAYS": "1", "FERTILE_BACKUP_WEEKS": "0"}),
              patch.object(BackupRemote, "delete", autospec=True, side_effect=BackupRemote.delete) as delete,
              patch.object(BackupRemote, "purge", autospec=True, side_effect=BackupRemote.purge) as purge):
            status, lines, _ = self.invoke("prune")
        self.assertIn("remote prune blocked by unreadable or corrupt retained recovery payload", status or "", lines)
        delete.assert_not_called()
        purge.assert_not_called()
        self.assertEqual(transport.list_files(remote_backup.COMMITS), commits)
        self.assertEqual(transport.list_files(remote_backup.OBJECTS), objects)
        target = self.root / "only-healthy-full"
        self.assertEqual(self.restore_snapshot(old, target)["point"], old)
        self.assertEqual(backup.verify(target)["stamp"], old)

    def test_hourly_can_publish_while_full_upload_is_waiting(self):
        previous = self.success("full")["point"]
        transfer, release = Event(), Event()
        original = BackupRemote.upload_tree
        def blocking_upload(transport, source, destination):
            if not transfer.is_set():
                transfer.set()
                if not release.wait(15):
                    raise TimeoutError("hourly backup did not finish during full transfer")
            return original(transport, source, destination)
        def run(kind):
            with tempfile.TemporaryDirectory(dir=self.root) as work:
                remote_backup.run_backup(SimpleNamespace(action=kind, seal_wal=False), self.box,
                                         self.remote_name, self.transport(), Path(work))
        def pg_command(_box, *command, **_kwargs):
            if command[0] == "psql":
                return "t"
            Path(command[command.index("--file") + 1]).write_text("synthetic dump")
        with (patch.object(backup.Box, "command", pg_command), patch.object(BackupRemote, "upload_tree", blocking_upload),
              redirect_stdout(io.StringIO()), ThreadPoolExecutor(max_workers=2) as pool):
            pending_full = pool.submit(run, "full")
            try:
                self.assertTrue(transfer.wait(10))
                pool.submit(run, "hourly").result(timeout=12)
                self.assertFalse(pending_full.done())
            finally:
                release.set()
            pending_full.result(timeout=12)
        found = self.read_inventory()
        first_hour = found.latest("hourly")
        new_full = found.latest("full")
        self.assertEqual(found.chain(first_hour)[0].id, previous)
        self.assertEqual(self.success("status", "--cached")["last_recoverable_point"], first_hour)
        hour = self.success("hourly")["point"]
        self.assertEqual(self.read_inventory().chain(hour)[0].id, new_full)

    def test_hourly_completion_preserves_full_published_after_parent_scan(self):
        previous = self.success("full")["point"]
        listed_commits, release_hour = Event(), Event()
        original = BackupRemote.list_files

        def pause_hour(transport, relative):
            files = original(transport, relative)
            if relative == remote_backup.COMMITS and not listed_commits.is_set():
                listed_commits.set()
                if not release_hour.wait(15):
                    raise TimeoutError("full did not publish during hourly scan")
            return files

        def run(kind):
            with tempfile.TemporaryDirectory(dir=self.root) as work:
                remote_backup.run_backup(SimpleNamespace(action=kind, seal_wal=False), self.box,
                                         self.remote_name, self.transport(), Path(work))

        def pg_command(_box, *command, **_kwargs):
            if command[0] == "psql":
                return "t"
            Path(command[command.index("--file") + 1]).write_text("synthetic dump")

        with (patch.object(backup.Box, "command", pg_command), patch.object(BackupRemote, "list_files", pause_hour),
              redirect_stdout(io.StringIO()), ThreadPoolExecutor(max_workers=2) as pool):
            pending_hour = pool.submit(run, "hourly")
            try:
                self.assertTrue(listed_commits.wait(10))
                pool.submit(run, "full").result(timeout=12)
                self.assertFalse(pending_hour.done())
            finally:
                release_hour.set()
            pending_hour.result(timeout=12)
        found = self.read_inventory()
        new_full = found.latest("full")
        hour = found.latest("hourly")
        self.assertEqual([point.id for point in found.chain(hour)], [previous, hour])
        state = self.success("status", "--cached")
        self.assertEqual(state["last_recoverable_point"], max(new_full, hour))
        self.assertEqual(state["last_full_at"], remote_backup.iso_point(new_full))
        self.assertEqual(state["last_hourly_at"], remote_backup.iso_point(hour))

    def test_alert_after_one_hour_even_if_integer_age_rounds_down(self):
        point = "20261127T030000.000000Z"
        state = {"last_point": point}
        start = remote_backup.point_time(point)
        self.assertFalse(remote_backup.status_fields(state, start + timedelta(hours=1))["alert"])
        self.assertTrue(remote_backup.status_fields(state, start + timedelta(hours=1, microseconds=1))["alert"])
        self.assertTrue(remote_backup.status_fields({}, start)["alert"])


if __name__ == "__main__":
    unittest.main()
