"""True PG17 drop/restore with a live WAL writer and precision-sensitive Parquet."""
import errno
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import time
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

try:
    import pyarrow as pa
    import pyarrow.parquet as parquet
except ModuleNotFoundError as error:
    if error.name not in {"pyarrow", "pyarrow.parquet"}:
        raise
    pa = parquet = None

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
spec = importlib.util.spec_from_file_location("backup", REPO / "scripts/backup.py")
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)
PG_TOOLS = ("initdb", "pg_ctl", "postgres", "psql", "createdb", "dropdb", "pg_dump", "pg_restore")
MISSING_PG = [name for name in PG_TOOLS if shutil.which(name) is None]
RESTORE = REPO / "scripts/restore.sh"


def write_checksums(snapshot):
    (snapshot / "SHA256SUMS").write_text("".join(
        f"{backup.digest(snapshot / path)}  {path}\n" for path in sorted(backup.members(snapshot))))


def filesystem_state(root):
    state = {}
    for path in (root, *root.rglob("*")):
        stat = path.stat()
        state[path.relative_to(root)] = (stat.st_ino, stat.st_mode, stat.st_mtime_ns,
                                         path.read_bytes() if path.is_file() else None)
    return state


class Snapshots(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_checksum_mismatch_reports_first_file_and_bounds_reads(self):
        box = self.root / "box"
        box.mkdir()
        snapshot = self.root / "snapshot"
        for tree in backup.BASE_TREES:
            (snapshot / tree).mkdir(parents=True)
        (snapshot / "snapshot.json").write_text(json.dumps({
            "format": 1, "source": "ib", "database": "web", "has_database": False,
            "trees": dict.fromkeys(backup.BASE_TREES, True),
        }))
        first = snapshot / "catalog/a file"
        last = snapshot / "catalog/z file"
        last.write_bytes(b"last")
        first.write_bytes(b"first")
        write_checksums(snapshot)

        def assert_failure(reason, hashed):
            expected = f"SHA256SUMS mismatch: {reason}"
            before = filesystem_state(self.root)
            with patch.object(backup, "digest", wraps=backup.digest) as digest:
                with self.assertRaises(ValueError) as error:
                    backup.verify(snapshot)
                self.assertEqual(str(error.exception), expected)
                self.assertEqual([call.args[0] for call in digest.call_args_list], hashed)
            result = subprocess.run(
                [RESTORE, snapshot, "--dry-run"],
                env={"PATH": os.environ["PATH"], "FERTILE_ROOT": str(box)},
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn(expected, result.stderr)
            self.assertEqual(filesystem_state(self.root), before)

        last.unlink()
        assert_failure("missing catalog/z file", [])
        last.write_bytes(b"last")
        extra = snapshot / "config/extra"
        extra.touch()
        assert_failure("unexpected config/extra", [])
        extra.unlink()
        last.write_bytes(b"bad last")
        first.write_bytes(b"bad first")
        assert_failure("checksum differs for catalog/a file", [first])
        extra = snapshot / "config/extra\u2028line"
        extra.touch()
        assert_failure("unexpected " + repr("config/extra\u2028line"), [])

    def test_retired_inputs_only_restore_to_isolation(self):
        root = self.root / "box"
        data = root / "data"
        retired = Path("catalog/historical/yahoo/SYN.XNYS")
        generation = "generation-" + "a" * 32
        published = data / retired / generation
        published.mkdir(parents=True)
        (published / "dataset.json").write_text(json.dumps({
            "schema": 1, "source": "yahoo", "series_id": "SYN.XNYS",
        }))
        (published / "source.parquet").write_bytes(b"synthetic only")
        (published.parent / "current").symlink_to(generation)
        (published.parent / ".lock").touch()
        state = data / "finance-state/historical/yahoo-daily/1-DAY-LAST"
        state.mkdir(parents=True)
        (state / "catalog.json").write_text("{}")
        research = data / "research/SYN.XNYS"
        research.mkdir(parents=True)
        (research / "dataset.json").write_text('{"price_basis":"yahoo_chart_split_normalized"}')
        (research / "yahoo-lineage.json").write_text('{"evidence":"synthetic"}')
        (research / "bars.parquet").write_bytes(b"old synthetic")
        with (patch.dict(os.environ, {"FERTILE_ROOT": str(root)}, clear=True),
              patch.object(backup.Box, "exists", return_value=False),
              patch.object(backup.Box, "sql", return_value="0")):
            box = backup.Box()
            for remote in (True, False):
                new = self.root / f"capture-{remote}"
                new.mkdir()
                backup.capture_snapshot(box, new, remote=remote, recovery=True)
                self.assertFalse((new / retired).exists())
                self.assertFalse((new / state.relative_to(data)).exists())
                self.assertFalse((new / research.relative_to(data)).exists())
            self.assertTrue((published / "source.parquet").exists())
            old = self.root / "archive"
            shutil.copytree(new, old)
            saved = old / retired
            shutil.copytree(published, saved / generation)
            (saved / "current.json").write_text(json.dumps({"generation":generation}))
            shutil.copytree(research, old / "research/SYN.XNYS")
            write_checksums(old)
            with self.assertRaisesRegex(ValueError, "isolated"):
                backup.verify_restore(box, old, (box.data, "separate", None))
            with self.assertRaisesRegex(ValueError, "isolated"):
                backup.verify_restore(box, old, (self.root / "unused", box.db, None))
            with self.assertRaisesRegex(ValueError, "retired"):
                backup.verify_restore(box, new, (box.data, box.db, None))
            target = self.root / "quarantine"
            targets = target, "isolated_web", None
            meta = backup.verify_restore(box, old, targets)
            backup.restore(box, old, meta, False, targets)
            self.assertFalse((target / retired / "current").exists())
            for path in (retired / "current.json", retired / generation / "source.parquet",
                         Path("research/SYN.XNYS/yahoo-lineage.json"), Path("research/SYN.XNYS/bars.parquet")):
                self.assertEqual((target / path).read_bytes(), (old / path).read_bytes())
            self.assertEqual(backup.verify(old), meta)

    def test_versioned_history_round_trip_without_postgres(self):
        root = self.root / "box"
        data = root / "data"
        series_rel = Path("historical/fred/SYN.XNYS")
        series = data / "catalog" / series_rel
        current, previous = ("generation-" + letter * 32 for letter in ("a", "b"))
        for name in (current, previous, ".staging"):
            generation = series / name
            generation.mkdir(parents=True)
            (generation / "dataset.json").write_text(json.dumps({
                "schema": 1, "source": "fred", "series_id": "SYN.XNYS",
            }))
            (generation / "source.parquet").write_bytes(b"generated " + name.encode())
        (series / ".lock").touch()
        (series / "current").symlink_to(current)
        research_root = data / "research"
        research = research_root / "SYN.XNYS"
        research.mkdir(parents=True)
        (research / "dataset.json").write_text('{"price_basis":"raw_unadjusted"}')
        (research / "price.parquet").write_bytes(b"synthetic bars")
        with patch.dict(os.environ, {"FERTILE_ROOT": str(root), "FERTILE_RESEARCH_ROOT": str(research_root)}, clear=True):
            box = backup.Box()
            copy_payload = backup.copy_payload_file

            def verify_lock(*args):
                if args[-1] == series_rel / current / "source.parquet":
                    with (series / ".lock").open("rb") as other:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return copy_payload(*args)

            with (patch.object(backup.Box, "exists", return_value=False),
                  patch.object(backup.Box, "sql", return_value="0"),
                  patch.object(backup, "copy_payload_file", side_effect=verify_lock)):
                snapshot = backup.backup(box, recovery=True)
                archived = snapshot / "catalog" / series_rel
                self.assertEqual(set(p.name for p in archived.iterdir()), {"current.json", current})
                self.assertEqual(json.loads((archived / "current.json").read_bytes()), {"generation": current})
                self.assertEqual((snapshot / "research/SYN.XNYS/price.parquet").read_bytes(),
                                 (research / "price.parquet").read_bytes())
                target = self.root / "restored"
                targets = target, "restored_web", None
                meta = backup.verify_restore(box, snapshot, targets)
                backup.restore(box, snapshot, meta, False, targets)
        from install_runtime import snapshot_index
        for relative in ("data", "data/replay"):
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                copied = base / relative / "catalog"
                shutil.copytree(target / "catalog", copied, symlinks=True)
                self.assertTrue(snapshot_index(base, ("data",)))
                pointer = copied / series_rel / "current"
                pointer.unlink()
                pointer.symlink_to("generation-" + "f"*32)
                with self.assertRaises(ValueError):
                    snapshot_index(base, ("data",))
        restored = target / "catalog" / series_rel
        self.assertEqual(os.readlink(restored / "current"), current)
        self.assertTrue((restored / ".lock").is_file())
        self.assertEqual((restored / "current/source.parquet").read_bytes(),
                         (archived / current / "source.parquet").read_bytes())
        self.assertEqual((restored / "current/dataset.json").read_bytes(),
                         (archived / current / "dataset.json").read_bytes())
        self.assertFalse((restored / "current.json").exists())
        self.assertEqual((target / "research/SYN.XNYS/price.parquet").read_bytes(),
                         (research / "price.parquet").read_bytes())
        self.assertEqual(backup.verify(snapshot), meta)

        (archived / "current.json").write_text('{"generation":"../../elsewhere"}')
        with self.assertRaisesRegex(ValueError, "SHA256SUMS mismatch"):
            backup.verify(snapshot)
        write_checksums(snapshot)
        with self.assertRaisesRegex(ValueError, "invalid historical generation pointer"):
            backup.verify(snapshot)

    def test_published_historical_trade_days_and_bars_round_trip(self):
        root = self.root / "box"
        data = root / "data"
        trades = Path("catalog/historical/binance-spot-trades/BTCUSDT.BINANCE")
        bars = Path("catalog/historical/ibkr-minute/1-MINUTE-LAST")
        state = Path("finance-state/historical/ibkr-minute/1-MINUTE-LAST")
        for folder in (trades / ".staging", bars / ".finance-collector/active", bars / "data/bar/SYN", state):
            (data / folder).mkdir(parents=True)
        locks = [data / trades / ".writer.lock", data / bars / ".finance-collector/writer.lock"]
        for lock in locks:
            lock.touch()
        for private in (trades / ".staging", bars / ".finance-collector/active"):
            (data / private / "unpublished.parquet").write_bytes(b"unpublished")
        metadata = json.dumps({"source": "ibkr-minute", "spec": "1-MINUTE-LAST", "id": "synthetic"})
        (data / bars / ".finance-collector/source.json").write_text(metadata)
        (data / state / "catalog.json").write_text(metadata)
        (data / state / "watermarks.json").write_text("{}")
        partitions = [trades / "2026-11-01.parquet", trades / "2026-11-02.parquet",
                      bars / "data/bar/SYN/published.parquet"]
        for i, part in enumerate(partitions):
            if parquet is not None:
                parquet.write_table(pa.table({"ts_ns": list(range(i+1))}), data / part)
            else:
                (data / part).write_bytes(b"synthetic")
        copy = backup.copy_payload_file

        def checked_copy(*args):
            if args[-1].suffix == ".parquet":
                lock = locks[0] if "binance-spot-trades" in args[-1].parts else locks[1]
                lock = args[0] / lock.relative_to(data / "catalog")
                with lock.open("rb") as handle, self.assertRaises(BlockingIOError):
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            copy(*args)

        with (patch.dict(os.environ, {"FERTILE_ROOT": str(root)}, clear=True),
              patch.object(backup.Box, "exists", return_value=False),
              patch.object(backup.Box, "sql", return_value="0"),
              patch.object(backup, "copy_payload_file", side_effect=checked_copy)):
            box = backup.Box()
            with self.assertRaisesRegex(ValueError, "FERTILE_BACKUP_HISTORICAL_SOURCES"):
                backup.copy_tree_payload(data / "catalog", self.root / "rejected", "catalog", None, remote=True)
            box.historical_sources = {"binance-spot-trades", "ibkr-minute"}
            for remote in (False, True):
                archive = self.root / f"snapshot-{remote}"
                archive.mkdir()
                backup.capture_snapshot(box, archive, remote=remote, recovery=True)
                target = self.root / f"restored-{remote}"
                targets = target, "isolated_web", None
                restoring = backup.Box()
                meta = backup.verify_restore(restoring, archive, targets)
                backup.restore(restoring, archive, meta, False, targets)
                self.assertEqual(len(list(target.rglob("*.parquet"))), len(partitions))
                for i, part in enumerate(partitions):
                    self.assertEqual((target / part).read_bytes(), (data / part).read_bytes())
                    if parquet is not None:
                        self.assertEqual(parquet.read_table(target / part).num_rows, i+1)
                for lock in locks:
                    self.assertTrue((target / lock.relative_to(data)).is_file())
                self.assertEqual((target / state / "catalog.json").read_text(), metadata)
                backup.copy_tree_payload(target / "catalog", self.root / f"rebackup-{remote}", "catalog", None)
        unknown = data / "catalog/historical/unknown/SYN"
        unknown.mkdir(parents=True)
        (unknown / "daily.parquet").touch()
        with self.assertRaisesRegex(ValueError, "unrecognized historical layout"):
            backup.copy_tree_payload(data / "catalog", self.root / "unsupported", "catalog", None)

    def test_historical_backup_refuses_non_local_current_pointer(self):
        catalog = self.root / "catalog"
        series = catalog / "historical/fred/SYN.XNYS"
        series.mkdir(parents=True)
        (series / ".lock").touch()
        (series / "current").symlink_to("../other")
        for remote in (True, False):
            with self.subTest(remote=remote):
                with self.assertRaisesRegex(ValueError, "invalid historical generation pointer"):
                    target = self.root / f"snapshot-{remote}"
                    backup.copy_tree_payload(catalog, target, "catalog", None, remote=remote)

    def test_explicit_targets_and_dry_run_offline(self):
        root = self.root / "box"
        live = root / "data-paper"
        live.mkdir(parents=True)
        (live / "active").write_text("new version")
        snapshot = self.root / "snapshot"
        for tree in backup.BASE_TREES:
            (snapshot / tree).mkdir(parents=True)
        payload = snapshot / "config/runtime.env"
        payload.write_text("FERTILE_MARKET_SOURCE=ib\n")
        (snapshot / "snapshot.json").write_text(json.dumps({
            "format": 1, "source": "ib", "database": "web", "has_database": False,
            "trees": dict.fromkeys(backup.BASE_TREES, True),
        }))
        write_checksums(snapshot)
        target = root / "isolated"
        env = {"PATH": os.environ["PATH"], "FERTILE_ROOT": str(root), "PGDATABASE": "postgres",
               "FERTILE_DATA_ROOT": str(live), "FERTILE_RESEARCH_ROOT": str(root / "data/research/active"),
               "PGHOST": str(self.root / "missing-socket"), "PGPASSFILE": str(self.root / "missing-passfile"),
               "TMPDIR": str(self.root)}
        commands = self.root / "commands"
        commands.mkdir()
        psql = commands / "psql"
        psql.write_text("#!/bin/sh\n"
                        "test \"$*\" = '-XqAt --set ON_ERROR_STOP=1 --dbname postgres' || exit 9\n"
                        "test \"$(cat)\" = \"SELECT EXISTS(SELECT FROM pg_database WHERE datname='isolated_web')\" || exit 9\n"
                        "printf 'f\\n'\n")
        psql.chmod(0o700)

        def run(*args, stub_postgres=True):
            path = f"{commands}:{env['PATH']}" if stub_postgres else env["PATH"]
            return subprocess.run([RESTORE, snapshot, *args], env={**env, "PATH": path},
                                  capture_output=True, text=True, timeout=10)

        flags = ("--target-data-root", target, "--target-database", "isolated_web")
        original = filesystem_state(self.root)
        for args in ((), flags[:2], flags[2:], ("--dry-run", *flags[:2])):
            result = run(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("specify both --target-data-root and --target-database", result.stderr)
        result = run("--dry-run", *flags)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SHA256 verified", result.stdout)
        self.assertIn("target_database=isolated_web", result.stdout)
        self.assertIn("SHA256 verified", run("--dry-run").stdout)
        self.assertFalse(target.exists())
        for overwrite in ((), ("--overwrite",)):
            with self.subTest(overwrite=overwrite):
                result = run("--dry-run", *flags, *overwrite, stub_postgres=False)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("cannot check occupancy of target database isolated_web", result.stderr)
        self.assertEqual(run("--dry-run", stub_postgres=False).returncode, 0)
        self.assertEqual(filesystem_state(self.root), original)

        target.mkdir()
        empty = filesystem_state(self.root)
        for overwrite in ((), ("--overwrite",)):
            with self.subTest(overwrite=overwrite):
                result = run("--dry-run", *flags, *overwrite)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("SHA256 verified", result.stdout)
                self.assertEqual(result.stderr, "")
                self.assertEqual(filesystem_state(self.root), empty)

        state = target / "finance-state"
        state.mkdir()
        marker = state / "version"
        marker.write_text("existing target")
        occupied = filesystem_state(self.root)
        result = run("--dry-run", *flags, stub_postgres=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(f"non-empty restore directory: {target}; use --overwrite", result.stderr)
        self.assertEqual(filesystem_state(self.root), occupied)
        result = run("--dry-run", *flags, "--overwrite")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Warning: non-empty restore directory: {target}; restore will replace", result.stderr)
        self.assertIn(f"Warning: non-empty restore directory: {state}; restore will replace this directory",
                      result.stderr)
        self.assertEqual(filesystem_state(self.root), occupied)
        marker.unlink()
        state.rmdir()
        target.rmdir()

        research = root / "data/research/isolated"
        research.mkdir(parents=True)
        (research / "existing").write_text("legacy snapshot leaves this in place")
        occupied = filesystem_state(self.root)
        result = run("--dry-run", *flags, "--target-research-root", research)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(f"non-empty restore directory: {research}; use --overwrite", result.stderr)
        result = run("--dry-run", *flags, "--target-research-root", research, "--overwrite")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Warning: non-empty restore directory: {research}; restore will keep this directory",
                      result.stderr)
        self.assertEqual(filesystem_state(self.root), occupied)

        for path in (root, root / "config", live / "nested", root / "data/ibgateway", root / "data/ibgateway-live"):
            result = run("--dry-run", "--target-data-root", path, *flags[2:])
            self.assertNotEqual(result.returncode, 0)
        payload.write_text("corrupted")
        result = run("--dry-run", *flags)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA256SUMS mismatch", result.stderr)
        self.assertFalse(target.exists())
        self.assertFalse((root / "run").exists())
        self.assertFalse((root / "config").exists())
        self.assertEqual((live / "active").read_text(), "new version")

    def test_gateway_login_state_cannot_be_a_backup_source(self):
        data = self.root / "data"
        data.mkdir()
        self.assertEqual(backup.backup_locations(self.root, {})[1], data)
        for name in ("ibgateway", "ibgateway-live"):
            directory = data / name
            directory.mkdir()
            for settings in ({"FERTILE_DATA_ROOT": str(directory)},
                             {"FERTILE_BACKUP_CATALOG": str(directory / "nested")}):
                with self.subTest(settings=settings):
                    with self.assertRaisesRegex(ValueError, "backup source overlaps private IB Gateway state"):
                        backup.backup_locations(self.root, settings)

    def test_private_strategy_cannot_be_captured_by_a_hard_link_under_another_name(self):
        cache = self.root / "private-strategies"
        cache.mkdir()
        source = cache / ("a" * 64 + ".json")
        source.write_bytes(b"private-strategy-fixture")
        for kind, name in (("finance-state", "alias.json"), ("config", "options.json"),
                           ("catalog", "alias.parquet"), ("research", "alias.parquet")):
            tree = self.root / kind
            tree.mkdir()
            (tree / name).hardlink_to(source)
            for remote in (False, True):
                with self.subTest(kind=kind, remote=remote):
                    target = self.root / f"snapshot-{kind}-{remote}"
                    with self.assertRaisesRegex(ValueError, "hard link"):
                        backup.copy_tree_payload(tree, target, kind, None, remote=remote)
                    self.assertFalse((target / name).exists())

    def test_research_catalog_capture_skips_inbox_and_restore_preserves_it(self):
        catalog = self.root / "research"
        bars = catalog / "SYN.XNYS/data/bar/closed.parquet"
        bars.parent.mkdir(parents=True)
        bars.write_bytes(b"synthetic")
        inbox = catalog / "research-v2"
        inbox.mkdir(mode=0o700)
        for name in ("requests.sqlite", "requests.sqlite-wal", "dataset.json", "alias.parquet"):
            (inbox / name).write_bytes(b"private fixture")
        before = filesystem_state(catalog)
        for remote in (False, True):
            target = self.root / f"snapshot-{remote}"
            self.assertTrue(backup.copy_tree_payload(catalog, target, "research", None, remote=remote))
            self.assertEqual((target / bars.relative_to(catalog)).read_bytes(), b"synthetic")
            self.assertFalse((target / "research-v2").exists())
        box = SimpleNamespace(trees={"research": catalog})
        for present in (False, True):
            with self.assertRaisesRegex(ValueError, "research inbox"):
                backup.check_restore_trees(box, {"trees": {"research": present}})
        backup.check_restore_trees(box, {"trees": {}})
        self.assertEqual(filesystem_state(catalog), before)
        with self.assertRaisesRegex(ValueError, "research inbox"):
            list(backup.members(self.root / "research"))
        other = self.root / "another"
        other.mkdir()
        (other / "research-v2").symlink_to(inbox, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            list(backup.payload_files(other, "research"))

    def test_retired_history_scan_never_opens_either_research_control_directory(self):
        research = self.root / "research"
        for name in ("research-v2", "drive-colab"):
            (research / name).mkdir(mode=0o700, parents=True)
        with patch.object(backup, "retired_dataset", side_effect=AssertionError):
            self.assertFalse(backup.has_retired_payload(research, "research"))
        # Keep the independent guard against restoring on top of live state.
        with self.assertRaisesRegex(ValueError, "research inbox"):
            backup.check_restore_tree(research)
        sample = research / "retired"
        sample.mkdir()
        (sample / "dataset.json").write_text('{"source":"yahoo-daily"}')
        self.assertTrue(backup.has_retired_payload(research, "research"))

    def test_drive_coordinator_ledger_and_plaintext_are_outside_general_snapshots(self):
        research = self.root / "research"
        private = research / "drive-colab"
        private.mkdir(mode=0o700, parents=True)
        for name in ("colab-tasks-v1.sqlite", "dataset.json", "staged.parquet"):
            (private / name).write_bytes(b"synthetic")
        before = filesystem_state(research)
        for remote in (True, False):
            self.assertEqual(list(backup.payload_files(research, "research", remote=remote)), [])
        with self.assertRaisesRegex(ValueError, "Drive coordinator"):
            backup.check_backup_path(private)
        with self.assertRaisesRegex(ValueError, "Drive coordinator"):
            backup.check_restore_tree(research)
        self.assertEqual(filesystem_state(research), before)

    def test_private_ledger_and_log_sources_are_outside_ordinary_backup_and_restore(self):
        data = self.root / "data"
        data.mkdir()
        for name, filename in (("private-accounts", "ledger.sqlite3"),
                               ("private-subaccounts", "routes-live.json"),
                               ("market-radar", "options-v1.sqlite"),
                               ("private-diagnostics", "finance-500000.jsonl"),
                               ("private-strategies", "example.json"),
                               ("research-v2", "requests.sqlite")):
            private = data / name
            private.mkdir()
            (private / filename).write_bytes(b"synthetic")
            self.assertEqual(backup.backup_locations(self.root, {})[1], data)
            reason = "private account or diagnostic"
            for settings in ({"FERTILE_DATA_ROOT": str(private)},
                             {"FERTILE_BACKUP_CATALOG": str(private / "nested")}):
                with self.assertRaisesRegex(ValueError, reason):
                    backup.backup_locations(self.root, settings)
            with self.assertRaisesRegex(ValueError, reason):
                backup.Box.select_targets(SimpleNamespace(root=self.root), private, "demo", None)
            tree = self.root / ("old-" + name) / "finance-state"
            nested = tree / "old-instance" / name
            nested.mkdir(parents=True)
            (nested / filename).write_bytes(b"synthetic")
            for remote in (True, False):
                with self.assertRaisesRegex(ValueError, reason):
                    list(backup.payload_files(tree, "finance-state", remote=remote))
            with self.assertRaisesRegex(ValueError, reason):
                list(backup.members(tree.parent))

    def test_archive_manifest_and_format_checked_before_mapping(self):
        box = SimpleNamespace(source="ib", db="mapped", data=self.root, trees={})
        metadata = dict(source="ib", database="original", has_database=True)
        with patch.object(backup, "verify", return_value=metadata):
            box.command = lambda *_: ";     dbname: original\n;     Format: TAR"
            with self.assertRaisesRegex(ValueError, "custom PostgreSQL archive"):
                backup.verify_restore(box, self.root / "snapshot", None)
            box.command = lambda *_: ";     dbname: mapped\n;     Format: CUSTOM"
            with self.assertRaisesRegex(ValueError, "archive database differs from snapshot manifest"):
                backup.verify_restore(box, self.root / "snapshot", None)

    def test_daily_weekly_retention(self):
        last = date(2026, 11, 22)
        snapshots = set()
        for i in range(42):
            for hour in ("04", "10"):
                path = self.root / ((last - timedelta(days=i)).strftime("%Y%m%d") + f"T{hour}0000.000000Z")
                path.mkdir()
                (path / "snapshot.json").write_text("{}")
                (path / "SHA256SUMS").write_text("")
                snapshots.add(path.name)
        unrelated = self.root / "keep-this-directory"
        unrelated.mkdir()
        backup.prune(SimpleNamespace(backups=self.root, days=7, weeks=4), set())
        keep = {p.name for p in backup.snapshots(self.root)}
        indices = {*range(7), 7, 14, 21}
        expected = {(last - timedelta(days=i)).strftime("%Y%m%dT100000.000000Z") for i in indices}
        self.assertEqual(keep, expected)
        self.assertTrue(unrelated.exists())
        print(f"Retention: {len(snapshots)} snapshots -> {len(keep)}, 7 days + 4 ISO weeks; unrelated dir intact")

    @unittest.skipIf(MISSING_PG, "PostgreSQL tools missing: " + ", ".join(MISSING_PG))
    def test_supervised_external_backup_uses_only_the_matching_database(self):
        from backup_postgres import endpoint_id
        root = self.root / "instance"
        socket = self.root / "socket"
        secrets = root / "secrets"
        for directory in (socket, secrets, root / "data"):
            directory.mkdir(parents=True, mode=0o700)
        pgdata = self.root / "pgdata"
        env = {"PATH": os.environ["PATH"], "PGUSER": "drill", "PGHOST": str(socket), "PGPORT": "55464"}

        def run(*args):
            return subprocess.run(args, env=env, text=True, capture_output=True, timeout=40, check=True)

        run("initdb", "--auth-local=trust", "--auth-host=reject", "--no-locale", "--encoding=UTF8",
            "--no-sync", "--username=drill", "-D", pgdata)
        run("pg_ctl", "-D", pgdata, "-l", self.root / "pg.log", "-w", "start",
            "-o", f"-h '' -k '{socket}' -p 55464")
        self.addCleanup(run, "pg_ctl", "-D", pgdata, "-m", "immediate", "-w", "stop")
        for database, marker in (("web", "local_marker"), ("external_web", "external_marker")):
            run("createdb", database)
            run("psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-d", database, "-c",
                f"CREATE TABLE {marker} (id int); INSERT INTO {marker} VALUES (1)")
        uri = f"postgresql://drill@localhost/external_web?host={socket}&port=55464"
        web = secrets / "web-database.env"
        web.write_text("DATABASE_URL=" + uri)
        web.chmod(0o600)
        settings = secrets / "backup-postgres.env"
        values = f"PGHOST={socket}\nPGPORT=55464\nPGDATABASE=external_web\nPGUSER=drill\n"
        auto = dict(env, FERTILE_ROOT=str(root), FERTILE_BACKUP_WEB_ENV=web.name,
                    FERTILE_BACKUP_DATABASE_ID=endpoint_id(uri), PGDATABASE="web", PGSERVICE="stale")
        with patch.dict(os.environ, auto, clear=True):
            with self.assertRaises(FileNotFoundError):
                backup.Box()
            settings.write_text(values.replace("external_web", "web"))
            settings.chmod(0o600)
            with self.assertRaisesRegex(ValueError, "differs from web"):
                backup.Box()
            settings.write_text(values)
            box = backup.Box()
            self.assertNotIn("PGSERVICE", box.pg)
            snapshot = backup.backup(box)
            self.assertEqual(backup.verify(snapshot)["database"], "external_web")
            toc = run("pg_restore", "--list", snapshot / "postgres.dump").stdout
            self.assertIn("external_marker", toc)
            self.assertNotIn("local_marker", toc)
            web.write_text("DATABASE_URL=" + uri.replace("external_web", "web"))
            with self.assertRaisesRegex(ValueError, "target changed"):
                backup.Box()

    @unittest.skipIf(MISSING_PG, "PostgreSQL tools missing: " + ", ".join(MISSING_PG))
    def test_restore_to_independent_targets(self):
        root = self.root / "box"
        live = root / "data-paper"
        state = live / "finance-state"
        socket = root / "run/postgres"
        for path in (state, socket, root / "config"):
            path.mkdir(parents=True)
        cfg = root / "config/runtime.env"
        cfg.write_text(f"FERTILE_DATA_ROOT={live}\nFERTILE_WEB_DATABASE=source_web\nFERTILE_POSTGRES_PORT=55462\n")
        pgdata = self.root / "pgdata"
        env = {"PATH": os.environ["PATH"], "FERTILE_ROOT": str(root),
               "PGHOST": str(socket), "PGPORT": "55462", "PGUSER": "drill"}

        def run(*args, check=True, overrides=None):
            result = subprocess.run(args, env={**env, **(overrides or {})}, text=True, capture_output=True, timeout=40)
            if check:
                self.assertEqual(result.returncode, 0, f"{args}: {result.stdout}\n{result.stderr}")
            return result

        def sql(database, statement):
            return run("psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-d", database, "-c", statement).stdout.strip()

        run("initdb", "--auth-local=trust", "--auth-host=reject", "--no-locale", "--encoding=UTF8",
            "--no-sync", "--username=drill", "-D", pgdata)
        run("pg_ctl", "-D", pgdata, "-l", self.root / "pg.log", "-w", "start",
            "-o", f"-h '' -k '{socket}' -p 55462")
        self.addCleanup(run, "pg_ctl", "-D", pgdata, "-m", "immediate", "-w", "stop", check=False)
        self.assertEqual(Path(sql("postgres", "SHOW data_directory")).resolve(), pgdata.resolve())
        run("createdb", "source_web")
        sql("source_web", "CREATE ROLE drill_reader; CREATE SCHEMA app; CREATE TABLE app.jobs (version text); "
            "INSERT INTO app.jobs VALUES ('before'); GRANT SELECT ON app.jobs TO drill_reader;")
        marker = state / "version"
        marker.write_text("before")
        snapshot = Path(run(REPO / "scripts/backup.sh").stdout.strip())
        marker.write_text("after")
        sql("source_web", "UPDATE app.jobs SET version='after'")
        cfg.write_text(cfg.read_text() + "# Newer runtime settings\n")
        expected_config = cfg.read_bytes()
        target = root / "data-rollback"
        flags = ("--target-data-root", target, "--target-database", "restored_web")
        exists = "SELECT EXISTS (SELECT FROM pg_database WHERE datname='restored_web')"
        query = "SELECT version, has_table_privilege('drill_reader','app.jobs','SELECT') FROM app.jobs"

        dry = run(RESTORE, snapshot, "--dry-run", *flags)
        self.assertIn("SHA256 verified", dry.stdout)
        self.assertIn("database=source_web", dry.stdout)
        self.assertIn("target_database=restored_web", dry.stdout)
        self.assertFalse(target.exists())
        self.assertEqual(sql("postgres", exists), "f")
        self.assertFalse((root / "run/restore-journal.json").exists())
        offline = run(RESTORE, snapshot, "--dry-run", overrides={"PGHOST": str(self.root / "missing-socket")})
        self.assertIn("SHA256 verified", offline.stdout)

        target.mkdir()
        blocker = target / "unexpected-file"
        blocker.write_text("keep")
        refused = run(RESTORE, snapshot, *flags, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("non-empty restore directory", refused.stderr)
        self.assertEqual(blocker.read_text(), "keep")
        self.assertEqual(sql("postgres", exists), "f")
        blocker.unlink()
        run(RESTORE, snapshot, *flags)
        self.assertEqual((target / "finance-state/version").read_text(), "before")
        self.assertEqual(sql("restored_web", query), "before|t")

        empty_root = root / "another-rollback"
        db_oid = "SELECT oid FROM pg_database WHERE datname='restored_web'"
        old_oid = sql("postgres", db_oid)
        before_dry_runs = filesystem_state(root)
        dry_flags = ("--dry-run", "--target-data-root", empty_root, *flags[2:])
        for overwrite in ((), ("--overwrite",)):
            with self.subTest(overwrite=overwrite):
                dry = run(RESTORE, snapshot, *dry_flags, *overwrite, check=False,
                          overrides={"TMPDIR": str(root)})
                if overwrite:
                    self.assertEqual(dry.returncode, 0, dry.stderr)
                    self.assertIn("Warning: non-empty target database: restored_web; restore will replace this database",
                                  dry.stderr)
                else:
                    self.assertEqual(dry.returncode, 1, dry.stderr)
                    self.assertIn("non-empty target database: restored_web; use --overwrite", dry.stderr)
                self.assertEqual(sql("restored_web", query), "before|t")
                self.assertEqual(sql("postgres", db_oid), old_oid)
                self.assertEqual(filesystem_state(root), before_dry_runs)

        refused = run(RESTORE, snapshot, "--target-data-root", empty_root, *flags[2:], check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("non-empty target database", refused.stderr)
        self.assertFalse(empty_root.exists())
        run("createdb", "empty_web")
        dry = run(RESTORE, snapshot, "--dry-run", "--target-data-root", empty_root, "--target-database", "empty_web")
        self.assertIn("SHA256 verified", dry.stdout)
        self.assertEqual(dry.stderr, "")
        self.assertFalse(empty_root.exists())
        run(RESTORE, snapshot, "--target-data-root", empty_root, "--target-database", "empty_web")
        self.assertEqual(sql("empty_web", query), "before|t")
        self.assertEqual((empty_root / "finance-state/version").read_text(), "before")

        (target / "finance-state/version").write_text("replace this target")
        sql("restored_web", "UPDATE app.jobs SET version='replace this target'")
        shim_dir = self.root / "commands"
        shim_dir.mkdir()
        shim = shim_dir / "pg_restore"
        shim.write_text('#!/bin/sh\nif test "$1" = --exit-on-error; then exit 75; fi\nexec "$REAL_RESTORE" "$@"\n')
        shim.chmod(0o700)
        failed = run(RESTORE, snapshot, *flags, "--overwrite", check=False,
                     overrides={"PATH": f"{shim_dir}:{env['PATH']}", "REAL_RESTORE": shutil.which("pg_restore")})
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("75", failed.stderr)
        self.assertEqual(sql("restored_web", query), "replace this target|t")
        self.assertEqual((target / "finance-state/version").read_text(), "replace this target")
        self.assertFalse((root / "run/restore-journal.json").exists())

        run(RESTORE, snapshot, *flags, "--overwrite")
        self.assertEqual((target / "finance-state/version").read_text(), "before")
        self.assertEqual(sql("restored_web", query), "before|t")
        self.assertEqual(marker.read_text(), "after")
        self.assertEqual(sql("source_web", query), "after|t")
        self.assertEqual(cfg.read_bytes(), expected_config)
        self.assertFalse((target / "config").exists())

    @unittest.skipIf(MISSING_PG, "PostgreSQL tools missing: " + ", ".join(MISSING_PG))
    @unittest.skipIf(pa is None, "PyArrow missing for the Parquet recovery drill")
    def test_restore(self):
        root = self.root / "box"
        data = root / "data/replay"
        state = data / "finance-state"
        catalog = data / "catalog"
        research = root / "data/research"
        socket = root / "run/postgres"
        for path in (state / "backtests", state / "collector", catalog / "data/bar/SPY.XNYS",
                     catalog / ".finance-collector", root / "config", root / "secrets", socket):
            path.mkdir(parents=True)
        cfg = root / "config/runtime.env"
        cfg.write_text("FERTILE_MARKET_SOURCE=replay\nFERTILE_POSTGRES_PORT=55461\n")
        secret = root / "secrets/web.env"
        secret.write_text("MUST_STAY_LOCAL")
        private = root / "config/optional-private.env"
        private.write_text("MUST_STAY_LOCAL")
        meta = {"source": "replay", "spec": "1-MINUTE-LAST", "id": "test-catalog-88"}
        watermark = {"SPY.XNYS": 86400000000000}
        (state / "collector/catalog.json").write_text(json.dumps(meta))
        (catalog / ".finance-collector/source.json").write_text(json.dumps(meta))
        (state / "collector/watermarks.json").write_text(json.dumps(watermark))
        work = catalog / ".finance-collector/active"
        work.mkdir()
        (work / "partial.parquet").write_text("unfinished")
        rel = Path("data/bar/SPY.XNYS/committed.parquet")
        table = pa.table({"ts_event": [watermark["SPY.XNYS"]], "close": pa.array(
            [Decimal("123.000000000123456")], type=pa.decimal128(30, 15))})
        parquet.write_table(table, catalog / rel)
        dataset = research / "TEST.XNYS/dataset.json"
        dataset.parent.mkdir(parents=True)
        dataset.write_text('{"instrument":"TEST.XNYS"}\n')
        research_rel = Path("TEST.XNYS/data/bar/published.parquet")
        (research / research_rel).parent.mkdir(parents=True)
        parquet.write_table(table, research / research_rel)
        (research / ".import-aside").mkdir()
        (research / ".import-aside/not-committed.parquet").write_text("unpublished")
        db = state / "backtests/jobs.sqlite3"
        pgdata = self.root / "pgdata"
        env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
        env.update(FERTILE_ROOT=str(root), PGHOST=str(socket), PGPORT="55461", PGDATABASE="web_drill", PGUSER="drill")
        for name in ["FERTILE_DATA_ROOT", "FERTILE_RESEARCH_ROOT", "FERTILE_MARKET_SOURCE", "FERTILE_BACKUP_REMOTE", "PGSERVICE"]:
            env.pop(name, None)
        targets = ("--target-data-root", data, "--target-database", "web_drill",
                   "--target-research-root", research, "--overwrite")

        def run(*args, check=True):
            result = subprocess.run(args, env=env, text=True, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, check=False, timeout=40)
            if check and result.returncode:
                self.fail(f"{args}: {result.stdout}\n{result.stderr}")
            return result

        def sql(statement):
            return run("psql", "-XAt", "--set", "ON_ERROR_STOP=1", "-c", statement).stdout.strip()

        run("initdb", "--auth-local=trust", "--auth-host=reject", "--no-locale", "--encoding=UTF8",
            "--no-sync", "--username=drill", "-D", pgdata)
        run("pg_ctl", "-D", pgdata, "-l", self.root / "pg.log", "-w", "start",
            "-o", f"-h '' -k '{socket}' -p 55461")
        self.addCleanup(run, "pg_ctl", "-D", pgdata, "-m", "immediate", "-w", "stop", check=False)
        active = run("psql", "-XAt", "-d", "postgres", "-c", "SHOW data_directory").stdout.strip()
        self.assertEqual(Path(active).resolve(), pgdata.resolve())
        run("createdb", "web_drill")
        sql("CREATE SCHEMA app; CREATE SCHEMA blog; "
            "CREATE TABLE app.ledger(id bigint generated always as identity, pnl numeric(30,15)); "
            "CREATE TABLE blog.entries (id int primary key, title text);"
            "INSERT INTO app.ledger(pnl) VALUES (6000000000000.123456789012345), (-0.000000000000001); "
            "INSERT INTO blog.entries VALUES (17, '备份恢复'); "
            "COMMENT ON DATABASE web_drill IS 'preserve database metadata'; "
            "REVOKE CREATE, TEMPORARY ON DATABASE web_drill FROM PUBLIC;")
        query = ("SELECT id,pnl FROM app.ledger ORDER BY id; SELECT * FROM blog.entries; "
                 "SELECT last_value,is_called FROM app.ledger_id_seq; "
                 "SELECT shobj_description(oid,'pg_database'),ARRAY(SELECT acl::text FROM unnest(datacl) acl ORDER BY acl::text) FROM pg_database WHERE datname=current_database();")
        expected = sql(query)
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, idempotency_key TEXT UNIQUE)")
            conn.execute("INSERT INTO jobs VALUES(1,'queued-job')")
            conn.commit()
            conn.execute("INSERT INTO jobs VALUES(2,'uncommitted')")
            first = Path(run(REPO / "scripts/backup.sh").stdout.strip())
            first_inode = (first / "catalog" / rel).stat().st_ino
            research_inode = (first / "research" / research_rel).stat().st_ino
            conn.rollback()
            snapshot = Path(run(REPO / "scripts/backup.sh").stdout.strip())
            self.assertEqual((snapshot / "catalog" / rel).stat().st_ino, first_inode)
            self.assertEqual((snapshot / "research" / research_rel).stat().st_ino, research_inode)
        self.assertFalse((snapshot / "research/.import-aside").exists())
        self.assertFalse((snapshot / "catalog/.finance-collector/active").exists())
        self.assertFalse(any(p.name.endswith(("-wal", "-shm")) for p in snapshot.rglob("*")))
        self.assertFalse(any(b"MUST_STAY_LOCAL" in p.read_bytes() for p in snapshot.rglob("*") if p.is_file()))
        with closing(sqlite3.connect(snapshot / "finance-state/backtests/jobs.sqlite3")) as saved:
            self.assertEqual(saved.execute("SELECT * FROM jobs").fetchall(), [(1, "queued-job")])
        escape = root / "config/foo.yaml"
        escape.symlink_to(secret)
        self.assertNotEqual(run(REPO / "scripts/backup.sh", check=False).returncode, 0)
        self.assertFalse(any(root.glob("backups/.incomplete-*")))
        escape.unlink()
        dry = run(REPO / "scripts/restore.sh", snapshot, "--dry-run")
        self.assertIn("SHA256 verified", dry.stdout)
        protected = self.root / "guarded"
        ledger = protected / "research/research-v2/requests.sqlite"
        ledger.parent.mkdir(mode=0o700, parents=True)
        ledger.write_bytes(b"unsynced synthetic plan")
        before = filesystem_state(protected)
        for extra in (("--dry-run",), ()):
            refused = run(RESTORE, snapshot, "--target-data-root", protected, "--target-database",
                          "guarded_drill", "--overwrite", *extra, check=False)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("research inbox", refused.stderr)
            self.assertEqual(filesystem_state(protected), before)
            self.assertFalse((root / "run/restore-journal.json").exists())
        broken = self.root / "broken"
        shutil.copytree(snapshot, broken)
        (broken / "config/runtime.env").write_text("corrupted")
        refused = run(REPO / "scripts/restore.sh", broken, *targets, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("SHA256SUMS mismatch", refused.stderr)
        self.assertEqual(sql(query), expected)
        # The replacement target may already be gone after a disk incident.
        run("dropdb", "web_drill")
        shutil.rmtree(state)
        shutil.rmtree(catalog)
        shutil.rmtree(research)
        result = run(REPO / "scripts/restore.sh", snapshot, *targets)
        self.assertIn("Before-restore snapshot:", result.stdout)
        self.assertEqual(sql(query), expected)
        self.assertEqual(parquet.read_table(catalog / rel), table)
        self.assertEqual(parquet.read_table(research / research_rel), table)
        self.assertEqual(dataset.read_text(), '{"instrument":"TEST.XNYS"}\n')
        self.assertNotEqual((catalog / rel).stat().st_ino, (snapshot / "catalog" / rel).stat().st_ino)
        self.assertEqual(json.loads((state / "collector/watermarks.json").read_text()), watermark)
        self.assertEqual(json.loads((catalog / ".finance-collector/source.json").read_text()), meta)
        self.assertEqual(json.loads((state / "collector/catalog.json").read_text()), meta)
        with closing(sqlite3.connect(db)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM jobs").fetchall(), [(1, "queued-job")])
        sql("CREATE TABLE app.post_restore_only (x int);")
        # Interrupt only this drill's restore process group AFTER the previous
        # database was renamed. The next invocation must recover it first.
        guard_dir = self.root / "commands"
        guard_dir.mkdir()
        gate = self.root / "reached-create"
        shim = guard_dir / "pg_restore"
        shim.write_text("#!/bin/sh\nif test \"$1\" = --create; then touch \"$DRILL_GATE\"; sleep 120; fi\n"
                        "exec \"$REAL_RESTORE\" \"$@\"\n")
        shim.chmod(0o700)
        interrupted_env = dict(env, PATH=str(guard_dir) + ":" + env["PATH"], DRILL_GATE=str(gate),
                               REAL_RESTORE=shutil.which("pg_restore"))
        with subprocess.Popen([REPO / "scripts/restore.sh", snapshot, *targets], start_new_session=True,
                              env=interrupted_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as restore:
            try:
                deadline = time.monotonic() + 20
                while not gate.exists():
                    self.assertIsNone(restore.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.05)
                self.assertTrue((root / "run/restore-journal.json").exists())
            finally:
                if restore.poll() is None:
                    os.killpg(restore.pid, signal.SIGKILL)
                restore.wait()
            self.assertEqual(restore.returncode, -signal.SIGKILL)
        result = run(REPO / "scripts/restore.sh", snapshot, *targets)
        self.assertIn("Interrupted restore reconciled.", result.stdout)
        self.assertFalse((root / "run/restore-journal.json").exists())
        self.assertEqual(sql("SELECT to_regclass('app.post_restore_only') IS NULL"), "t")
        self.assertEqual(sql(query), expected)
        prior = Path(next(s.split(": ", 1)[1] for s in result.stdout.splitlines()
                          if s.startswith("Before-restore snapshot:")))
        self.assertIn("post_restore_only", run("pg_restore", "-l", prior / "postgres.dump").stdout)
        self.assertEqual(secret.read_text(), "MUST_STAY_LOCAL")
        self.assertEqual(private.read_text(), "MUST_STAY_LOCAL")
        legacy = self.root / "legacy"
        shutil.copytree(snapshot, legacy)
        shutil.rmtree(legacy / "research")
        manifest = legacy / "snapshot.json"
        meta_without_research = json.loads(manifest.read_text())
        del meta_without_research["trees"]["research"]
        manifest.write_text(json.dumps(meta_without_research))
        (legacy / "SHA256SUMS").write_text("".join(
            f"{backup.digest(legacy / path)}  {path}\n" for path in sorted(backup.members(legacy))))
        run(REPO / "scripts/restore.sh", legacy, *targets)
        self.assertEqual(parquet.read_table(research / research_rel), table)
        self.assertTrue(dataset.exists())
        print(run("postgres", "--version").stdout.strip())
        print(result.stdout.strip())
        print(expected)
        print("Checksum mismatch refused before writes; restore twice, secrets unchanged; "
              "SQLite WAL, market and research Parquet, source manifest and watermarks match. "
              "Restoring a legacy snapshot preserved the research catalog.")


class RestoreWriterGuards(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        data = self.root / "data"
        data.mkdir()
        with patch.dict(os.environ, {"FERTILE_ROOT": str(self.root)}, clear=True):
            self.box = backup.Box()
        self.targets = data, "restore_example", None
        self.box.select_targets(*self.targets)
        self.box.sql = lambda *_: "0"
        self.box.exists = lambda _: False

    def run_restore(self):
        backup.restore(self.box, self.root / "snapshot", {"trees": {}, "has_database": False},
                       True, self.targets)

    def test_active_writer_prevents_pre_restore_snapshot_and_swap(self):
        for name in (
            "finance-state/backtests/worker.lock",
            "finance-state/backtests/lease-1.lock",
            "finance-state/backtests/publishing-1.lock",
            "finance-state/market-wal/demo/stock/writer.lock",
            "finance-state/market-projection/demo/stock/writer.lock",
            "finance-state/decisions/simulate.sqlite3",
            "finance-state/decisions/paper-synthetic.sqlite3",
            "finance-state/historical/ibkr-pacing.lock",
            "finance-state/historical/demo/synthetic/writer.lock",
            "catalog/historical/demo/synthetic/.lock",
            "catalog/historical/binance-spot-trades/synthetic/.writer.lock",
        ):
            with self.subTest(name=name), patch.object(backup, "backup") as capture:
                lock = self.box.data / name
                lock.parent.mkdir(parents=True, exist_ok=True)
                with lock.open("ab") as held:
                    fcntl.flock(held, fcntl.LOCK_SH if name.endswith("/worker.lock") else fcntl.LOCK_EX)
                    with self.assertRaisesRegex(ValueError, "stop .*before restore"):
                        self.run_restore()
                capture.assert_not_called()
                self.assertEqual(self.box.fds, [])
                self.assertFalse((self.box.run / "restore-journal.json").exists())
                self.assertTrue(lock.is_file())

    def test_failed_publish_with_an_inherited_guard_blocks_restore_until_child_exits(self):
        state = self.box.data / "finance-state"
        queue = state / "backtests"
        queue.mkdir(parents=True)
        (queue / "worker.lock").touch()
        with closing(sqlite3.connect(queue / "jobs.sqlite3")) as db, db:
            db.execute("CREATE TABLE jobs(status TEXT)")
            db.execute("INSERT INTO jobs VALUES ('running')")
        lease = queue / "lease-17.lock"
        publishing = queue / "publishing-17.lock"
        with lease.open("xb") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            # A failed COMMIT can leave only the child holding this renamed inode.
            child = subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", "import sys; sys.stdin.buffer.read()"],
                pass_fds=(guard.fileno(),), stdin=subprocess.PIPE,
            )
        with child:
            try:
                lease.rename(publishing)
                self.assertIsNone(child.poll())
                with patch.object(backup, "backup") as capture:
                    with self.assertRaisesRegex(ValueError, "stop .*before restore"):
                        self.run_restore()
                    capture.assert_not_called()
                self.assertFalse((self.box.run / "restore-journal.json").exists())
                self.assertEqual(self.box.fds, [])
                for remote in (False, True):
                    target = self.root / f"copy-{remote}"
                    self.assertTrue(backup.copy_tree_payload(
                        state, target, "finance-state", None, remote=remote))
                    self.assertEqual([p.name for p in (target / "backtests").iterdir()],
                                     ["jobs.sqlite3"])
                    with closing(sqlite3.connect(target / "backtests/jobs.sqlite3")) as copy:
                        self.assertEqual(copy.execute("SELECT * FROM jobs").fetchall(), [("running",)])
            finally:
                child.communicate(timeout=5)
        self.assertEqual(child.returncode, 0)
        with publishing.open("rb") as writer:
            with backup.restore_locks(self.box):
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_lease_transition_during_snapshot_never_copies_transient_locks(self):
        state = self.box.data / "finance-state"
        queue = state / "backtests"
        queue.mkdir(parents=True)
        with closing(sqlite3.connect(queue / "jobs.sqlite3")) as db:
            db.execute("CREATE TABLE jobs(status TEXT)")
        lease = queue / "lease-4.lock"
        publishing = queue / "publishing-4.lock"
        for remote in (False, True):
            with lease.open("xb") as guard:
                fcntl.flock(guard, fcntl.LOCK_EX)
                # Resume each snapshot after the listed guard has changed name or gone.
                for before, after in ((lease, publishing), (publishing, None)):
                    files = backup.payload_files(state, "finance-state", remote=remote)
                    self.assertEqual(next(files), Path("backtests/jobs.sqlite3"))
                    if after:
                        before.rename(after)
                    else:
                        before.unlink()
                    self.assertEqual(list(files), [])

    def test_historical_pacing_metadata_is_not_a_series(self):
        directory = self.box.data / "finance-state/historical"
        directory.mkdir(parents=True)
        (directory / "ibkr-pacing.json").write_text("{}")
        (directory / "ibkr-pacing.lock").touch()
        with patch.object(backup, "backup", side_effect=OSError("reached snapshot")):
            with self.assertRaisesRegex(OSError, "reached snapshot"):
                self.run_restore()
        self.assertEqual(self.box.fds, [])

    def test_existing_history_can_be_backed_up_without_releasing_the_publisher_guard(self):
        series = self.box.catalog / "historical/example/series"
        series.mkdir(parents=True)
        lock = series / ".lock"
        lock.touch()
        with lock.open("rb") as writer:
            with backup.restore_locks(self.box):
                snapshot = backup.backup(self.box, recovery=True)
                self.assertTrue(backup.verify(snapshot)["trees"]["catalog"])
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_restore_keeps_guards_during_capture_and_releases_after_failure(self):
        path = self.box.data / "finance-state/collector/writer.lock"
        path.parent.mkdir(parents=True)
        path.touch()

        def assert_busy(*args, **kwargs):
            with path.open("rb") as writer, self.assertRaises(BlockingIOError):
                fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            raise OSError("synthetic interruption")

        with patch.object(backup, "backup", side_effect=assert_busy):
            with self.assertRaisesRegex(OSError, "synthetic interruption"):
                self.run_restore()
        with path.open("rb") as writer:
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_interrupted_restore_does_not_rollback_under_an_active_projector(self):
        path = self.box.data / "finance-state/market-projection/demo/stock/writer.lock"
        path.parent.mkdir(parents=True)
        self.box.run.mkdir()
        journal = self.box.run / "restore-journal.json"
        journal.write_text(json.dumps({
            "location": {"FERTILE_DATA_ROOT": str(self.box.data)}, "db": self.box.db,
        }))
        with (path.open("ab") as held, patch.object(backup, "Box", return_value=self.box),
              patch.object(backup, "rollback_or_finish") as rollback):
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ValueError, "stop .*before restore"):
                with backup.restore_session(self.root, self.targets):
                    self.fail("unexpected admission")
            rollback.assert_not_called()
            self.assertTrue(journal.exists())


class UnreadableDirectories(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "data").mkdir()
        with patch.dict(os.environ, {"FERTILE_ROOT": str(self.root)}, clear=True):
            self.box = backup.Box()

    def deny_scan(self, directory):
        scandir = os.scandir

        def scan(path):
            if path == directory or path == str(directory):
                raise PermissionError(13, "Permission denied", str(directory))
            return scandir(path)

        return patch.object(os, "scandir", side_effect=scan)

    def take_backup(self):
        def dump(*args):
            self.assertEqual(args[0], "pg_dump")
            args[-1].write_bytes(b"synthetic dump")

        with patch.object(self.box, "exists", return_value=True), patch.object(self.box, "command", side_effect=dump):
            return backup.backup(self.box)

    def test_restore_scans_skipped_subtrees_even_after_successful_verification(self):
        snapshot = self.root / "clean"
        snapshot.mkdir()
        with (patch.object(self.box, "exists", return_value=False),
              patch.object(self.box, "sql", return_value="0")):
            backup.capture_snapshot(self.box, snapshot, recovery=True)
            meta = backup.verify_restore(self.box, snapshot, None)
            for parent in ("finance-state/.old-instance", "finance-state/run-old",
                           "catalog/market-events/legacy", "research/.old", "finance-state/secrets"):
                for name in ("private-accounts", "private-subaccounts", "private-diagnostics", "market-radar", "private-strategies"):
                    with self.subTest(parent=parent, name=name):
                        private = self.box.data / parent / name
                        private.mkdir(parents=True)
                        ledger = private / "kept"
                        ledger.write_bytes(b"synthetic")
                        for action, args in (
                            (backup.verify_restore, (self.box, snapshot, None)),
                            (backup.restore, (self.box, snapshot, meta, True, (None, None, None))),
                            (backup.remove_tree, (private.parent,)),
                        ):
                            with self.assertRaisesRegex(ValueError, "private account or diagnostic"):
                                action(*args)
                            self.assertEqual(ledger.read_bytes(), b"synthetic")
                        ledger.unlink()
                        private.rmdir()
            hidden = self.box.data / "finance-state/.old-instance"
            with self.deny_scan(hidden), self.assertRaises(OSError):
                backup.verify_restore(self.box, snapshot, None)
            sibling = self.box.data / "private-accounts"
            sibling.mkdir()
            kept = sibling / "kept"
            kept.write_bytes(b"synthetic")
            backup.restore(self.box, snapshot, meta, True, (None, None, None))
            self.assertEqual(kept.read_bytes(), b"synthetic")

    def test_unchanged_parquet_requires_two_content_reads_and_changed_size_skips_comparison(self):
        self.box.catalog.mkdir()
        stable = self.box.catalog / "same.parquet"
        changed = self.box.catalog / "changed.parquet"
        stable.write_bytes(b"stable")
        changed.write_bytes(b"old")
        previous = self.take_backup()
        inode = (previous / "catalog/same.parquet").stat().st_ino
        changed.write_bytes(b"new version")
        with patch.object(backup, "digest", wraps=backup.digest) as measured:
            snapshot = self.take_backup()
        reads = [call.args[0].name for call in measured.call_args_list]
        self.assertEqual(reads.count(stable.name), 2)
        self.assertEqual(reads.count(changed.name), 1)
        self.assertEqual((snapshot / "catalog/same.parquet").stat().st_ino, inode)
        self.assertEqual((snapshot / "catalog/changed.parquet").read_bytes(), b"new version")
        backup.verify(snapshot)

    def test_equal_size_different_content_never_overwrites_the_previous_snapshot(self):
        self.box.catalog.mkdir()
        source = self.box.catalog / "daily.parquet"
        source.write_bytes(b"first")
        previous = self.take_backup()
        source.write_bytes(b"other")
        with patch.object(backup, "prune"):
            current = self.take_backup()
        for snapshot, expected in ((previous, b"first"), (current, b"other")):
            self.assertEqual((snapshot / "catalog/daily.parquet").read_bytes(), expected)
            backup.verify(snapshot)

    def test_restore_refuses_unreadable_writer_directory_before_creating_backup(self):
        directory = self.box.data / "finance-state/market-projection"
        directory.mkdir(parents=True)
        with (patch.object(self.box, "sql", return_value="0"), self.deny_scan(directory),
              patch.object(backup, "backup") as capture, self.assertRaises(PermissionError)):
            backup.restore(self.box, self.root / "snapshot", {"trees": {}}, True, ())
        capture.assert_not_called()
        self.assertFalse((self.box.run / "restore-journal.json").exists())
        self.assertEqual(self.box.fds, [])

    def test_link_capacity_or_filesystem_boundary_keeps_independent_verified_copies(self):
        self.box.catalog.mkdir()
        source = self.box.catalog / "daily.parquet"
        source.write_bytes(b"published")
        previous = self.take_backup()
        for code in (errno.EXDEV, errno.EMLINK):
            with self.subTest(code=code), patch.object(os, "link", side_effect=OSError(code, "link unavailable")):
                with patch.object(backup, "prune"):
                    snapshot = self.take_backup()
                result = snapshot / "catalog/daily.parquet"
                self.assertFalse(result.samefile(previous / "catalog/daily.parquet"))
                self.assertEqual(result.read_bytes(), source.read_bytes())
                backup.verify(snapshot)
        with patch.object(os, "link", side_effect=PermissionError("denied")), self.assertRaises(PermissionError):
            self.take_backup()

    def test_changed_linked_payload_cannot_be_resealed_as_a_valid_snapshot(self):
        self.box.catalog.mkdir()
        source = self.box.catalog / "daily.parquet"
        source.write_bytes(b"published")
        previous = self.take_backup()
        check = backup.check_provenance

        def damage(stage):
            check(stage)
            (stage / "catalog/daily.parquet").write_bytes(b"corrupted")

        with patch.object(backup, "check_provenance", side_effect=damage):
            with self.assertRaisesRegex(ValueError, "changed"):
                self.take_backup()
        self.assertEqual(list(self.box.backups.iterdir()), [previous])
        recovered = self.take_backup()
        self.assertEqual((recovered / "catalog/daily.parquet").read_bytes(), source.read_bytes())
        backup.verify(recovered)

    def test_unreadable_partition_aborts_backup_before_publication(self):
        previous = self.take_backup()
        original = filesystem_state(previous)
        partition = self.box.catalog / "data/bar"
        partition.mkdir(parents=True)
        (partition / "daily.parquet").write_bytes(b"synthetic data")
        with self.deny_scan(partition), self.assertRaises(PermissionError) as failure:
            self.take_backup()
        self.assertEqual(failure.exception.filename, str(partition))
        self.assertEqual(list(self.box.backups.iterdir()), [previous])
        self.assertEqual(filesystem_state(previous), original)

    def test_catalog_created_before_its_copy_is_marked_for_restore(self):
        copy_tree_payload = backup.copy_tree_payload

        def create_then_copy(src, dst, kind, previous, **options):
            if kind == "catalog":
                src.mkdir()
                (src / "first.parquet").write_bytes(b"synthetic first partition")
            return copy_tree_payload(src, dst, kind, previous, **options)

        with patch.object(backup, "copy_tree_payload", side_effect=create_then_copy):
            snapshot = self.take_backup()
        self.assertTrue(backup.verify(snapshot)["trees"]["catalog"])
        self.assertEqual((snapshot / "catalog/first.parquet").read_bytes(), b"synthetic first partition")

        metadata = snapshot / "snapshot.json"
        inconsistent = json.loads(metadata.read_bytes())
        inconsistent["trees"]["catalog"] = False
        metadata.write_text(json.dumps(inconsistent))
        write_checksums(snapshot)
        with self.assertRaisesRegex(ValueError, "tree marked absent contains entries: catalog"):
            backup.verify(snapshot)

    def test_unreadable_historical_generation_aborts_backup(self):
        series = self.box.catalog / "historical/fred/DGS10"
        generation = series / ("generation-" + "a" * 32)
        partition = generation / "data"
        partition.mkdir(parents=True)
        (partition / "prices.parquet").write_bytes(b"synthetic data")
        (generation / "dataset.json").write_text(json.dumps({"schema": 1, "source": "fred", "series_id": "DGS10"}))
        (series / ".lock").touch()
        (series / "current").symlink_to(generation.name)
        with self.deny_scan(partition), self.assertRaises(PermissionError) as failure:
            self.take_backup()
        self.assertEqual(failure.exception.filename, str(partition))
        self.assertEqual(list(self.box.backups.iterdir()), [])

    def test_absent_inputs_allowed_but_unreadable_snapshot_rejected(self):
        snapshot = self.take_backup()
        self.assertEqual(backup.verify(snapshot)["trees"], dict.fromkeys(backup.ALLOWED_TREES, False))
        directory = snapshot / "catalog"
        for operation in (backup.verify, backup.sync_tree):
            with self.subTest(operation=operation.__name__), self.deny_scan(directory):
                with self.assertRaises(PermissionError) as failure:
                    operation(snapshot)
                self.assertEqual(failure.exception.filename, str(directory))


if __name__ == "__main__":
    unittest.main(verbosity=2)
