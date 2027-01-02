"""Comprehensive offline regression suite for #313 two-step production host migration:
1. Versioned Fertile rclone JSON export/import (re-auth, no-store, audit log without tokens,
   multi-purpose restricted remotes, native single-section rclone.conf compatibility,
   Google Cloud OAuth client JSON detection, legacy config/ or data/ root confirmation,
   OAuth revocation repair without re-entering business configs).
2. Field-level acceptance (#313 Section 4 exact example: CU 120 / threshold 15 / sessions 2,
   MINI fixed 2025-12-31 + live on, SUMMARY continuous, MBP-1 off, Theta 7-item overrides,
   IBKR shared budget & Indi/Futures independence, single-field mutation auto-sync + readback,
   raw single-line private key unlock without # public key comment, auto-bind derived pubkey,
   plaintext zero-leak guarantee, takeover report, never auto-enabling live trading or dispatch).
3. Adjacent-version pure migration (v1 -> v2 preserving missing end date without substituting
   latest ingested day), public-key-only hot upgrade (#311 reuse), local generate-and-sync
   candidate lifecycle (pending_sync -> uploaded_verified -> active), dry-run zero-write,
   and cross-interop between real `age` CLI and Python age v1 fallback.
4. Fault injection: wrong private key / recipient mismatch, corrupted ciphertext, incompatible
   version, untrusted publisher, missing snapshot, missing subdir permissions, offline retry
   without stale overwrite, readback mismatch, dual-host concurrent conflict, existing local
   config diff preview + confirmation, credential revocation non-resurrection, Section 3
   Strategy Library auto-discovery & Research v4 least-privilege Drive isolation.
5. Node.js DOM regression suite execution.
"""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import host_holder
import host_migration as hm
import production_market as market
import production_policy as policy
from host_config import Refused, admin_token, initialize, private_dir, read, write
from host_drive import (
    MIGRATION_RCLONE_SCHEMA,
    Drive,
    export_migration_rclone_json,
    import_rclone_payload,
)
from host_setup import Console, Server
from ibkr_config import load_ibkr


class _TTY(io.StringIO):
    def isatty(self) -> bool:
        return True


def _synthetic_paper() -> dict[str, str]:
    return {
        "mode": "paper",
        "account": "DU" + "41009",
        "username": "paperuser-synthetic",
        "password": "paper-secret-value-1",
    }


def _synthetic_live() -> dict[str, str]:
    return {
        "mode": "live",
        "account": "U" + "82009",
        "username": "liveuser-synthetic",
        "password": "live-secret-value-2",
    }


def _make_rclone_section(
    section: str,
    folder: str,
    *,
    scope: str = "drive",
    access: str = "acc-synthetic-1",
    refresh: str = "ref-synthetic-1",
    client_id: str | None = None,
    client_secret: str | None = None,
) -> str:
    tok = json.dumps(
        {"access_token": access, "refresh_token": refresh, "token_type": "Bearer"},
        separators=(",", ":"),
    )
    lines = [
        f"[{section}]",
        "type = drive",
        f"root_folder_id = {folder}",
        f"scope = {scope}",
        f"token = {tok}",
    ]
    if client_id and client_secret:
        lines.append(f"client_id = {client_id}")
        lines.append(f"client_secret = {client_secret}")
    return "\n".join(lines) + "\n"


class InMemoryDriveStore:
    """Deterministic in-memory Drive backend supporting lsjson, lsf, cat, rcat + fault injection."""

    def __init__(self, initial: dict[str, bytes] | None = None):
        self.files: dict[str, bytes] = dict(initial or {})
        self.fail_mode: str | None = (
            None  # "offline" | "oauth_revoked" | "permission_denied" | "corrupt_readback"
        )
        self.fail_on_write_suffix: str | None = None
        self.writes: list[str] = []
        self.reads: list[str] = []

    def handle_run(
        self,
        drive_self: Drive,
        *args: str,
        body: bytes = b"",
        candidate: bytes | None = None,
    ) -> bytes:
        # Persist setup-rclone.conf on candidate validation just like real Drive.run
        if self.fail_mode == "oauth_revoked":
            raise Refused("oauth_revoked")
        if self.fail_mode == "permission_denied":
            raise Refused("drive_permission_denied")
        if self.fail_mode == "offline":
            raise Refused("drive")

        if candidate is not None:
            write(drive_self.path, candidate)

        cmd = args[0]
        target = args[1] if len(args) > 1 else ""
        assert target.startswith("setup:"), f"unexpected remote: {target}"
        rel = target[len("setup:") :].strip("/")

        if cmd == "lsf":
            include = args[args.index("--include") + 1] if "--include" in args else ""
            rows = []
            for p in sorted(self.files):
                if "/" in p:
                    continue
                if include == "/fertile-v1-*.bin" and not (
                    p.startswith("fertile-v1-") and p.endswith(".bin")
                ):
                    continue
                rows.append(p)
            return ("\n".join(rows) + ("\n" if rows else "")).encode("utf-8")

        if cmd == "lsjson":
            prefix = (rel + "/") if rel else ""
            dirs: set[str] = set()
            entries: list[dict[str, object]] = []
            for p, data in sorted(self.files.items()):
                if not p.startswith(prefix):
                    continue
                rest = p[len(prefix) :]
                if not rest:
                    continue
                if "/" in rest:
                    dname = rest.split("/", 1)[0]
                    if dname not in dirs:
                        dirs.add(dname)
                        entries.append({"Name": dname, "Path": dname, "IsDir": True})
                else:
                    entries.append(
                        {"Name": rest, "Path": rest, "IsDir": False, "Size": len(data)}
                    )
            return json.dumps(entries).encode("utf-8")

        if cmd == "rcat":
            if self.fail_on_write_suffix and rel.endswith(self.fail_on_write_suffix):
                raise Refused("drive")
            self.writes.append(rel)
            if self.fail_mode == "corrupt_readback":
                # Simulate silent corruption on remote so mandatory readback catches it!
                self.files[rel] = body + b"X"
            else:
                self.files[rel] = body
            return b""

        if cmd == "cat":
            self.reads.append(rel)
            if rel not in self.files:
                raise Refused("drive")
            return self.files[rel]

        raise AssertionError(f"unsupported rclone cmd: {cmd}")

    def patch(self):
        return patch.object(
            Drive,
            "run",
            new=lambda drive_self, *a, **kw: self.handle_run(drive_self, *a, **kw),
        )


class _HostHarness:
    """Isolated production Console host under /tmp."""

    def __init__(self, root: Path, release: Path):
        self.root = root
        self.release = release
        for d in ("run", "config", "cache", "data/replay", "data/finance-state"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
        (self.root / "config/runtime.env").write_text(
            "FERTILE_MARKET_SOURCE=replay\nFERTILE_ENABLE_STRATEGY_SYNC=0\n",
            encoding="utf-8",
        )
        (self.root / "run/control.lock").touch(mode=0o600)
        self.private = private_dir(self.root / "secrets")
        initialize(self.private, "production", _TTY())
        self.key = admin_token(self.private)
        self.app = Console(self.root, self.release)
        self.session = self.app.authenticate("login", self.key)

    def invoke(self, action: str, **kwargs: object) -> dict:
        return self.app.dispatch(
            action, kwargs, self.app.config.revision(), self.session
        )

    def invoke_holder(
        self, action: str, *, confirm: bool = False, **kwargs: object
    ) -> dict:
        binding = hashlib.sha256(b"synthetic-holder-binding").hexdigest()
        return host_holder.invoke(
            self.app,
            {
                "binding": binding,
                "action": action,
                "args": kwargs,
                "revision": self.app.config.revision(),
                "confirmation": self.key if confirm else None,
            },
        )


class TwoStepMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(
            self.enterContext(TemporaryDirectory(prefix="fertile-313-"))
        ).resolve()
        self.release = self.tmp / "releases" / ("b" * 40)
        self.release.mkdir(parents=True)
        (self.release / "fertile").symlink_to(REPO)

    def _new_host(self, name: str) -> _HostHarness:
        host = _HostHarness(self.tmp / name, self.release)
        self.addCleanup(host.app.strategy.stop)
        return host

    def test_isolated_setup_starts_but_unavailable_python_age_provider_fails_closed(
        self,
    ):
        _, recipient = hm.generate_ephemeral_keypair()
        script = """
from pathlib import Path
import shutil
import sys
import unittest
sys.path.insert(0, sys.argv[1])
from host_setup_two_step_migration_test import _HostHarness, Refused, hm
host = _HostHarness(Path(sys.argv[2]), Path(sys.argv[3]))
try:
    assert host.session and "cryptography" not in sys.modules
    with unittest.TestCase().assertRaisesRegex(Refused, "^age_backend_unavailable$"):
        hm.age_encrypt(b"synthetic", sys.argv[4], use_cli=False)
    if shutil.which("age") and shutil.which("age-keygen"):
        identity, recipient = hm.generate_ephemeral_keypair(prefer_cli=True)
        sealed = hm.age_encrypt(b"synthetic", recipient)
        assert hm.age_decrypt(sealed, identity) == b"synthetic"
        assert "cryptography" not in sys.modules
finally:
    host.app.strategy.stop()
"""
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                "-B",
                "-c",
                script,
                str(REPO / "tests"),
                str(self.tmp / "isolated"),
                str(self.release),
                recipient,
            ],
            check=True,
            timeout=15,
        )

    def test_step1_rclone_json_export_import_security_native_conf_oauth_client_and_repair(
        self,
    ) -> None:
        host_a = self._new_host("host-a")
        store = InMemoryDriveStore(
            {
                "config/futures-roots.csv": b"root\nES\n",
                "data/history/.keep": b"",
                "data/macro/.keep": b"",
                "data/fundamentals/.keep": b"",
                "data/universe/.keep": b"",
                "backups/.keep": b"",
                "research/.keep": b"",
                "strategies/alpha-v1.json": b"{}",
            }
        )
        setup_conf = _make_rclone_section(
            "setup",
            "fertile-root-folder-id-01",
            scope="drive",
            access="acc-setup-secret",
            refresh="ref-setup-secret",
            client_id="cid-setup.apps.example.invalid",
            client_secret="csec-setup-secret",
        )
        strat_conf = _make_rclone_section(
            "strategies",
            "fertile-strat-folder-id-02",
            scope="drive.readonly",
            access="acc-strat-secret",
            refresh="ref-strat-secret",
        )
        res_conf = (
            _make_rclone_section(
                "research-dev", "fertile-rdev-folder-id-03", scope="drive.readonly"
            )
            + _make_rclone_section(
                "research-in", "fertile-rin-folder-id-04", scope="drive.readonly"
            )
            + _make_rclone_section(
                "research-out", "fertile-rout-folder-id-05", scope="drive.file"
            )
        )
        # Populate business secrets & age public key on Host A to prove export excludes them all!
        _, recip = hm.generate_ephemeral_keypair(prefer_cli=True)
        databento_key = "dbk-" + secrets.token_urlsafe(16)
        theta_key = "thk-" + secrets.token_urlsafe(16)

        with store.patch():
            host_a.invoke("drive", profile=setup_conf)
            write(host_a.private / "paper-strategies.conf", strat_conf.encode("utf-8"))
            write(
                host_a.private / "research-dispatcher-rclone.conf",
                res_conf.encode("utf-8"),
            )
            host_a.invoke("ibkr-channel", channel="paper", value=_synthetic_paper())
            host_a.invoke("ibkr-channel", channel="live", value=_synthetic_live())
            host_a.invoke("databento", value=databento_key)
            host_a.invoke("theta", value=theta_key)
            host_a.invoke("age-bind", recipient=recip)

            # 1) Export requires admin re-verification on both loopback HTTP and holder RPC!
            with self.assertRaisesRegex(Refused, "auth"):
                host_a.invoke("drive-export")
            with self.assertRaisesRegex(Refused, "auth"):
                host_a.invoke("drive-export", key="wrong-admin-key")
            with self.assertRaisesRegex(Refused, "auth"):
                host_a.invoke_holder("drive-export", confirm=False)

            # Verify HTTP response header Cache-Control: no-store and audit log contains ZERO tokens!
            server = Server(host_a.app, port=0)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(
                lambda: (
                    server.shutdown(),
                    server.server_close(),
                    thread.join(timeout=3),
                )
            )

            audit_buf = io.StringIO()
            with redirect_stdout(audit_buf):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                payload = json.dumps(
                    {
                        "action": "drive-export",
                        "args": {"key": host_a.key},
                        "revision": host_a.app.config.revision(),
                    }
                ).encode("utf-8")
                conn.request(
                    "POST",
                    "/api",
                    body=payload,
                    headers={
                        "Host": f"127.0.0.1:{port}",
                        "Origin": f"http://127.0.0.1:{port}",
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {host_a.session}",
                        "Content-Length": str(len(payload)),
                    },
                )
                resp = conn.getresponse()
                resp_body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader("Cache-Control"), "no-store")
                conn.close()

            audit_log = audit_buf.getvalue()
            self.assertIn("host-setup drive-export accepted", audit_log)
            for secret_val in (
                "acc-setup-secret",
                "ref-setup-secret",
                "csec-setup-secret",
                databento_key,
                theta_key,
                host_a.key,
            ):
                self.assertNotIn(secret_val, audit_log)

            exported = resp_body["export"]
            self.assertEqual(exported["schema"], MIGRATION_RCLONE_SCHEMA)
            self.assertEqual(exported["version"], 1)
            self.assertIn("刷新令牌", exported["warning"])
            self.assertEqual(
                set(exported["remotes"]),
                {"setup", "strategies", "research-dev", "research-in", "research-out"},
            )
            exported_text = json.dumps(exported)
            # Strictly excludes business API keys, IBKR passwords, admin token, and age keys
            for forbidden in (
                databento_key,
                theta_key,
                _synthetic_paper()["password"],
                _synthetic_live()["password"],
                host_a.key,
                recip,
            ):
                self.assertNotIn(forbidden, exported_text)

            # 2) Google Cloud OAuth client JSON is accurately detected and refused with actionable hint
            gcp_oauth_client = json.dumps(
                {
                    "installed": {
                        "client_id": "synthetic-client.apps.example.invalid",
                        "auth_uri": "https://accounts.example.invalid/o/oauth2/auth",
                        "token_uri": "https://oauth2.example.invalid/token",
                    }
                }
            )
            with self.assertRaises(Refused) as ctx:
                import_rclone_payload(gcp_oauth_client)
            self.assertEqual(str(ctx.exception), "google_oauth_client_json")
            self.assertIn("refresh_token", ctx.exception.details[0]["reason"])

            # Reject arbitrary/malicious keys or unknown purposes or over-privileged research scopes
            bad_scope = json.loads(exported_text)
            bad_scope["remotes"]["research-dev"]["scope"] = "drive"
            with self.assertRaisesRegex(Refused, "drive_config"):
                import_rclone_payload(json.dumps(bad_scope))
            bad_purpose = json.loads(exported_text)
            bad_purpose["remotes"]["unrelated"] = dict(
                bad_purpose["remotes"]["setup"], purpose="unrelated"
            )
            with self.assertRaisesRegex(Refused, "drive_config"):
                import_rclone_payload(json.dumps(bad_purpose))
            bad_cmd = json.loads(exported_text)
            bad_cmd["remotes"]["setup"]["config_command"] = "id"
            with self.assertRaisesRegex(Refused, "drive_config"):
                import_rclone_payload(json.dumps(bad_cmd))

            # 3) Import exported Fertile JSON on Empty Host B -> restores all 5 whitelisted remotes & discovers layout
            host_b = self._new_host("host-b")
            imp_res = host_b.invoke("drive", profile=json.dumps(exported))
            self.assertEqual(imp_res["format"], "fertile_json_v1")
            self.assertEqual(
                set(imp_res["purposes"]),
                {"setup", "strategies", "research-dev", "research-in", "research-out"},
            )
            self.assertTrue((host_b.private / "setup-rclone.conf").is_file())
            self.assertTrue(
                (host_b.private / "research-dispatcher-rclone.conf").is_file()
            )
            # Section 3: Strategy library discovered, grantsTradingAuthority=False
            self.assertFalse(
                imp_res["status"]["strategyLibrary"]["grantsTradingAuthority"]
            )
            self.assertIn(
                imp_res["status"]["strategyLibrary"]["source"],
                ("discovered", "dedicated"),
            )
            # Native single-section rclone.conf still works cleanly
            host_c = self._new_host("host-c")
            conf_res = host_c.invoke("drive", profile=setup_conf)
            self.assertEqual(conf_res["format"], "rclone_conf")

            # 4) Legacy setup pointing only to config/ prompts one-time common-root confirmation
            legacy_store = InMemoryDriveStore({"futures-roots.csv": b"root\nES\n"})
            host_d = self._new_host("host-d")
            with legacy_store.patch():
                leg_res = host_d.invoke("drive", profile=setup_conf)
                self.assertTrue(
                    leg_res["status"]["migration"]["rootConfirmationRequired"]
                )
                self.assertEqual(
                    leg_res["status"]["migration"]["rootNotice"],
                    "setup_root_config_only",
                )
                host_d.invoke("drive-confirm-root", confirmed=True)
                self.assertFalse(
                    host_d.app.status()["migration"]["rootConfirmationRequired"]
                )

            # 5) OAuth revocation -> repair Drive connection without wiping or re-entering business configs!
            store.fail_mode = "oauth_revoked"
            with self.assertRaisesRegex(Refused, "oauth_revoked"):
                host_a.invoke("migration-probe")
            self.assertEqual(host_a.app.status()["migration"]["oauthStatus"], "revoked")
            # Re-import refreshed token -> repairs Drive while preserving Databento/Theta/IBKR!
            store.fail_mode = None
            repaired_json = json.loads(exported_text)
            repaired_json["remotes"]["setup"]["token"]["refresh_token"] = (
                "ref-setup-repaired-2"
            )
            host_a.invoke("drive", profile=json.dumps(repaired_json))
            self.assertEqual(host_a.app.status()["migration"]["oauthStatus"], "ok")
            self.assertEqual(read(host_a.app.config.databento).decode(), databento_key)
            self.assertEqual(
                load_ibkr(host_a.root, channel="paper", read=False).allowed_account,
                _synthetic_paper()["account"],
            )

    def test_hot_upgrade_proof_is_bound_to_staged_files_even_after_offline_retry(self):
        import drive_migration as dm

        host = self._new_host("source-proof")
        store = InMemoryDriveStore({"config/.keep": b"", "data/history/.keep": b""})
        _, recipient = hm.generate_ephemeral_keypair(prefer_cli=True)
        with store.patch():
            host.invoke(
                "drive", profile=_make_rclone_section("setup", "fertile-root-folder-10")
            )
            host.invoke("databento", value="dbk-initial-123456")
            host.invoke("theta", value="thk-initial-123456")
            cfg = policy.current(host.app.config)
            write(host.app.config.production, policy.validate(cfg))
            host.invoke("age-bind", recipient=recipient)
            be = dm.HostDriveAdapter(host.app.drive, readonly=True)

            def inspect():
                return dm.inspect_local_host_config_state(host.root, backend=be)

            self.assertTrue(
                inspect()["local_config_complete"], inspect()["missing_reasons"]
            )
            self.assertFalse(
                any(b"local_config_proof" in obj for obj in store.files.values())
            )
            store.fail_mode = "offline"
            host.invoke("databento", value="dbk-new-123456")
            theta = host.app.config.theta
            data = theta.read_bytes()
            theta.unlink()
            store.fail_mode = None
            self.assertTrue(host.app.migration.retry_pending_sync()["synced"])
            self.assertIn("local_config_proof_mismatch", inspect()["missing_reasons"])
            write(theta, data)
            self.assertTrue(inspect()["local_config_complete"])
            host.invoke_holder("remove-credential", confirm=True, source="theta")
            self.assertFalse(theta.exists())
            self.assertTrue(
                inspect()["local_config_complete"], inspect()["missing_reasons"]
            )

    def test_history_switch_syncs_verified_target_and_retries_offline(self) -> None:
        host = self._new_host("switch")
        store = InMemoryDriveStore({"config/.keep": b"", "data/history/.keep": b""})
        identity, pub = hm.generate_ephemeral_keypair(prefer_cli=True)
        with store.patch():
            host.invoke(
                "drive", profile=_make_rclone_section("setup", "fertile-root-folder-10")
            )
            host.invoke("databento", value="dbk-initial-123456")
            host.invoke("age-bind", recipient=pub)
            initial = store.files[hm.REMOTE_COMMIT_LATEST]

            def switch(*, target_primary, limit):
                self.assertIsNone(limit)
                if not target_primary:
                    return {"switched": False}
                cfg = policy.current(host.app.config)
                cfg.update(
                    primary=target_primary,
                    backup="",
                    history_encryption="plaintext",
                    password="",
                    key="1" * 64,
                )
                write(host.app.config.production, policy.validate(cfg))
                return {"switched": True}

            with patch.object(
                host.app.production, "migrate_legacy_history", side_effect=switch
            ):
                host.invoke("migrate-history-plaintext")
                self.assertEqual(initial, store.files[hm.REMOTE_COMMIT_LATEST])
                for mode, folder in (
                    (None, "synced-history-folder-01"),
                    ("offline", "synced-history-folder-02"),
                ):
                    store.fail_mode = mode
                    result = host.invoke(
                        "migrate-history-plaintext", target_primary=folder
                    )["migration"]
                    self.assertTrue(result["switched"])
                    self.assertEqual(result["config_sync"]["synced"], not mode)
                    if mode:
                        self.assertEqual(result["config_sync"]["state"], "pending_sync")
                        self.assertEqual(initial, store.files[hm.REMOTE_COMMIT_LATEST])
                        store.fail_mode = None
                        self.assertTrue(
                            host.app.migration.retry_pending_sync()["synced"]
                        )
                    new = store.files[hm.REMOTE_COMMIT_LATEST]
                    self.assertNotEqual(initial, new)
                    initial = new
                    path = json.loads(new)["age"]["path"]
                    saved = json.loads(hm.age_decrypt(store.files[path], identity))[
                        "collection"
                    ]
                    self.assertEqual(
                        (saved["primary"], saved["history_encryption"]),
                        (folder, "plaintext"),
                    )

    def test_field_level_acceptance_single_field_sync_and_raw_private_key_two_step_restore(
        self,
    ) -> None:
        """Exact #313 Section 4 field-level acceptance drill across Old Host A -> Empty Host B."""
        host_a = self._new_host("old-host-a")
        store = InMemoryDriveStore(
            {
                "config/futures-roots.csv": b"root\nES\n",
                "data/history/.keep": b"",
                "data/universe/.keep": b"",
                "backups/.keep": b"",
                "research/.keep": b"",
            }
        )
        setup_conf = _make_rclone_section("setup", "fertile-root-folder-10")
        res_conf = (
            _make_rclone_section(
                "research-dev", "fertile-rdev-folder-11", scope="drive.readonly"
            )
            + _make_rclone_section(
                "research-in", "fertile-rin-folder-12", scope="drive.readonly"
            )
            + _make_rclone_section(
                "research-out", "fertile-rout-folder-13", scope="drive.file"
            )
        )
        # Generate real disposable age keypair via real age-keygen CLI (when available)
        raw_identity, recipient = hm.generate_ephemeral_keypair(prefer_cli=True)
        # Ensure we test unlocking with ONLY the raw private key line (NO # public key comment!)
        self.assertNotIn("#", raw_identity)

        databento_key = "dbk-" + secrets.token_urlsafe(20)
        theta_key = "thk-" + secrets.token_urlsafe(20)
        smtp_draft = {
            "host": "smtp.example.invalid",
            "port": 465,
            "tls": "implicit",
            "username": "mailer-user",
            "password": "mailer-secret-password",
            "from": "sender@example.invalid",
            "to": "owner@example.invalid",
        }

        with store.patch():
            host_a.invoke("drive", profile=setup_conf)
            write(
                host_a.private / "research-dispatcher-rclone.conf",
                res_conf.encode("utf-8"),
            )
            host_a.invoke("ibkr-channel", channel="paper", value=_synthetic_paper())
            host_a.invoke("ibkr-channel", channel="live", value=_synthetic_live())
            host_a.invoke("databento", value=databento_key)
            host_a.invoke("theta", value=theta_key)
            host_a.invoke_holder(
                "production",
                confirm=True,
                smtp={"operation": "save", "account": smtp_draft},
            )
            # Configure plain config (neutral account refs ONLY)
            host_a.invoke(
                "plain-config-save",
                value={
                    "risk_rules": {"max_drawdown_pct": "12.5"},
                    "risk_limits": {
                        "account_ref_paper_01": {"max_order_usd": "5000.00"}
                    },
                    "strategy_bindings": [
                        {
                            "account_ref": "account_ref_paper_01",
                            "strategy": "mean-rev",
                            "version": "v2.1",
                        }
                    ],
                    "storage_budget": {
                        "budget_gib": 96,
                        "cache": "",
                        "history_encryption": "plaintext",
                    },
                    "research_directories": {
                        "development": "research/development",
                        "inbox": "research/inbox",
                        "results": "research/results",
                        "holdout": "research/holdout",
                    },
                    "notification_rules": {"enabled": True, "channels": ["email"]},
                },
            )
            # Bind age public key on Host A (NO private key stored on Host A!)
            host_a.invoke("age-bind", recipient=recipient)

            # Configure exact #313 field-level production settings:
            # - Equity -> Databento: MINI fixed 2025-12-31 AND live on, SUMMARY continuous, Trades off, MBP-1 off
            # - Option -> ThetaData: Pro tier with live_trades explicitly OFF
            # - Indi -> IBKR enabled, Futures -> IBKR disabled (with pre-saved profile), shared lines 80 / reserve 10
            prod_cfg = dict(
                policy.DEFAULT,
                asset_sources={
                    "option": "thetadata",
                    "indi": "ibkr",
                    "equity": "databento",
                    "futures": "",
                },
                source_profiles={
                    "futures": {
                        "ibkr": {
                            "futures": {
                                "live": True,
                                "history": True,
                                "history_start": "2024-01-02",
                                "history_end": "2025-06-30",
                            }
                        }
                    }
                },
                databento=True,
                databento_license="private-equities",
                eq_archive=True,
                eq_mini=True,
                eq_mini_mode="live_and_history",
                eq_mini_start="2024-06-01",
                eq_mini_end="2025-12-31",
                eq_mini_end_mode="fixed",
                eq_live=True,
                eq_daily=True,
                eq_daily_start="2020-01-02",
                eq_daily_end="",
                eq_daily_end_mode="continuous",
                eq_tick_trades_mode="off",
                eq_tick_mbp1_mode="off",
                eq_l1=False,
                eq_unmetered=True,
                eq_official=True,
                theta="pro",
                theta_license="private-options",
                archive_theta=True,
                theta_items={
                    "chain": {"enabled": True},
                    "daily_oi": {"enabled": True},
                    "minute_ohlcv": {"enabled": True},
                    "historical_trade_quote": {"enabled": True},
                    "eod_greeks": {"enabled": True},
                    "minute_greeks": {"enabled": True},
                    "live_trades": {"enabled": False},
                },
                ib=True,
                ib_license="private-underlying",
                archive_ib=True,
                ib_indi_enabled=True,
                ib_indi_live=True,
                ib_indi_history=True,
                ib_indi_history_start="2024-01-02",
                ib_futures_enabled=False,
                ib_lines=80,
                ib_reserve=10,
                budget_gib=96,
                primary="hist-primary-folder-11",
                backup="hist-backup-folder-12",
            )
            host_a.invoke("production", value=prod_cfg)

            # Configure Colab v4: CU budget 120, low threshold 15, max concurrent sessions 2
            with patch.object(
                host_a.app.research_manager, "validate", return_value=None
            ):
                host_a.invoke(
                    "research-save",
                    key=host_a.key,
                    email="research@example.invalid",
                    drive="",
                    budget="120",
                    threshold="15",
                    sessions=2,
                    authorization=True,
                    policy="",
                )
            rev_before_single_edit = host_a.app.status()["migration"][
                "lastCommittedRevision"
            ]
            self.assertTrue(rev_before_single_edit)

            # Mutate ONLY ONE single field (CU budget 120 -> 135 -> back to 120, and MINI end date) WITHOUT re-entering any API Key!
            with patch.object(
                host_a.app.research_manager, "validate", return_value=None
            ):
                host_a.invoke(
                    "research-save",
                    key=host_a.key,
                    email="research@example.invalid",
                    drive="",
                    budget="135",
                    threshold="15",
                    sessions=2,
                    authorization=True,
                    policy="",
                )
            rev_after_cu_edit = host_a.app.status()["migration"][
                "lastCommittedRevision"
            ]
            self.assertNotEqual(rev_before_single_edit, rev_after_cu_edit)
            # Set back to exact #313 example value 120 via single-field edit
            with patch.object(
                host_a.app.research_manager, "validate", return_value=None
            ):
                host_a.invoke(
                    "research-save",
                    key=host_a.key,
                    email="research@example.invalid",
                    drive="",
                    budget="120",
                    threshold="15",
                    sessions=2,
                    authorization=True,
                    policy="",
                )
            final_rev = host_a.app.status()["migration"]["lastCommittedRevision"]
            self.assertNotEqual(rev_after_cu_edit, final_rev)
            self.assertEqual(host_a.app.status()["migration"]["syncState"], "active")

            # Verify single atomic commit pointer & immutable batch objects have ZERO sensitive values!
            self.assertNotIn(hm.REMOTE_PLAIN_LATEST, store.files)
            self.assertNotIn(hm.REMOTE_AGE_LATEST, store.files)
            commit_remote_text = store.files[hm.REMOTE_COMMIT_LATEST].decode("utf-8")
            commit_obj = json.loads(commit_remote_text)
            plain_remote_text = store.files[commit_obj["plain"]["path"]].decode("utf-8")
            meta_remote_text = store.files[commit_obj["age"]["meta_path"]].decode(
                "utf-8"
            )
            for secret_val in (
                databento_key,
                theta_key,
                _synthetic_paper()["account"],
                _synthetic_paper()["password"],
                _synthetic_live()["account"],
                _synthetic_live()["password"],
                smtp_draft["password"],
                "ref-synthetic-1",
                "acc-synthetic-1",
                raw_identity,
            ):
                self.assertNotIn(secret_val, commit_remote_text)
                self.assertNotIn(secret_val, plain_remote_text)
                self.assertNotIn(secret_val, meta_remote_text)

            # Export rclone JSON from Host A, then shut down Host A
            exported_rclone = json.dumps(
                export_migration_rclone_json(host_a.app.config)
            )

            # ---- Empty Host B (fresh defaults: budget 32 GiB, all sources off, sessions 1) ----
            host_b = self._new_host("empty-host-b")
            # Blank host cannot write defaults to Drive!
            self.assertEqual(
                host_b.app.migration.sync_after_mutation("accidental_default")["state"],
                "blocked_blank_host",
            )

            # STEP 1: Import rclone JSON ONLY
            step1 = host_b.invoke("drive", profile=exported_rclone)
            self.assertTrue(step1["migrationProbe"]["has_age_snapshot"])
            self.assertEqual(step1["status"]["migration"]["pageMode"], "unlock_restore")
            # Plain config auto-restored with ZERO credentials visible
            b_plain = host_b.app.migration.load_plain_config()
            self.assertEqual(b_plain["risk_rules"]["max_drawdown_pct"], "12.5")
            self.assertEqual(b_plain["strategy_bindings"][0]["strategy"], "mean-rev")
            self.assertFalse(host_b.app.config.databento.exists())
            self.assertFalse(host_b.app.config.theta.exists())
            self.assertNotIn(databento_key, json.dumps(step1))

            # STEP 2: Unlock once with ONLY raw single-line private key (NO # public key comment!)
            preview_res = host_b.invoke("age-unlock-preview", identity=raw_identity)
            preview = preview_res["preview"]
            self.assertEqual(preview["derived_recipient"], recipient)
            self.assertFalse(preview["existing_config_present"])
            self.assertTrue(preview["items"]["ibkr_paper"])
            self.assertTrue(preview["items"]["ibkr_live"])
            self.assertTrue(preview["items"]["databento"])
            self.assertTrue(preview["items"]["theta"])
            self.assertTrue(preview["items"]["smtp"])

            apply_res = host_b.invoke(
                "age-unlock-apply",
                ticket=preview["ticket"],
                confirm_overwrite=False,
                confirm_takeover_isolated=True,
            )
            unlock = apply_res["unlock"]
            self.assertTrue(unlock["restored"])
            self.assertEqual(unlock["derived_recipient"], recipient)
            self.assertEqual(unlock["verification_state"], "decrypt_restore_verified")

            # Verify EVERY SINGLE field in persisted storage, status UI echo, and effective request plan!
            # 1) Credentials (Paper & Live IBKR, Databento, ThetaData, SMTP draft kept unapplied)
            self.assertEqual(
                load_ibkr(host_b.root, channel="paper", read=False).allowed_account,
                _synthetic_paper()["account"],
            )
            self.assertEqual(
                load_ibkr(host_b.root, channel="live", read=False).allowed_account,
                _synthetic_live()["account"],
            )
            self.assertEqual(read(host_b.app.config.databento).decode(), databento_key)
            self.assertIn(theta_key, read(host_b.app.config.theta).decode())
            self.assertTrue(host_b.app.config.smtp.exists())
            self.assertFalse((host_b.private / "web-smtp-primary.env").exists())

            # 2) Persisted & UI collection parameters
            b_prod = policy.current(host_b.app.config)
            b_status = host_b.app.status()
            b_prod_ui = b_status["production"]
            self.assertEqual(b_prod["eq_mini_mode"], "live_and_history")
            self.assertEqual(b_prod["eq_mini_end_mode"], "fixed")
            self.assertEqual(b_prod["eq_mini_end"], "2025-12-31")
            self.assertTrue(b_prod["eq_live"])
            self.assertTrue(b_prod["eq_daily"])
            self.assertEqual(b_prod["eq_daily_end_mode"], "continuous")
            self.assertEqual(b_prod["eq_daily_end"], "")
            self.assertEqual(b_prod["eq_tick_trades_mode"], "off")
            self.assertEqual(b_prod["eq_tick_mbp1_mode"], "off")
            self.assertFalse(b_prod["eq_l1"])
            self.assertEqual(b_prod["theta"], "pro")
            self.assertFalse(b_prod["theta_items"]["live_trades"]["enabled"])
            self.assertTrue(b_prod["ib_indi_enabled"])
            self.assertFalse(b_prod["ib_futures_enabled"])
            self.assertEqual(b_prod["ib_lines"], 80)
            self.assertEqual(b_prod["ib_reserve"], 10)
            # Saved pre-switch/disabled Futures profile preserved!
            self.assertEqual(
                b_prod["source_profiles"]["futures"]["ibkr"]["futures"]["history_end"],
                "2025-06-30",
            )
            # Effective equity request plan matches exact fixed vs continuous & tick off
            plan = market.equity_collection_plan(b_prod)
            self.assertEqual(plan["mini"]["user_end_mode"], "fixed")
            self.assertEqual(plan["mini"]["user_end"], "2025-12-31")
            self.assertEqual(plan["mini"]["requestable_end"], "2025-12-31")
            self.assertTrue(plan["mini"]["live"])
            self.assertEqual(plan["daily"]["user_end_mode"], "continuous")
            self.assertEqual(plan["daily"]["user_end"], "")
            self.assertEqual(plan["ticks"]["trades"]["mode"], "off")
            self.assertEqual(plan["ticks"]["mbp1"]["mode"], "off")
            self.assertEqual(b_prod_ui["eq_mini_end"], "2025-12-31")
            self.assertEqual(b_prod_ui["eq_tick_mbp1_mode"], "off")

            # 3) Colab v4 settings restored & dispatcher kept PAUSED (never auto-dispatches!)
            b_res_prof = host_b.app.research_manager.profile()
            self.assertEqual(b_res_prof["cu_budget_limit"], "120")
            self.assertEqual(b_res_prof["low_cu_threshold"], "15")
            self.assertEqual(b_res_prof["max_concurrent_sessions"], 2)
            self.assertEqual(b_status["researchV4"]["cuBudgetLimit"], "120")
            self.assertEqual(b_status["researchV4"]["lowCuThreshold"], "15")
            self.assertEqual(b_status["researchV4"]["maxConcurrentSessions"], 2)
            self.assertFalse(b_status["researchV4"]["enabled"])

            # 4) Takeover report & execution safety: live trading NEVER auto-enabled!
            takeover = unlock["takeover"]
            self.assertFalse(takeover["live_trading_auto_enabled"])
            self.assertFalse(takeover["dispatch_auto_enabled"])
            self.assertTrue(takeover["restored"])
            self.assertTrue(takeover["pending_verification"])
            self.assertTrue(takeover["blocked_reasons"])
            self.assertFalse(host_b.app.strategy.subaccounts.armed_channels["live"])
            self.assertFalse(host_b.app.strategy.subaccounts.armed_channels["paper"])

            # 5) Auto-bound derived public key on Host B continues syncing decryptable by ORIGINAL raw private key!
            self.assertEqual(b_status["migration"]["pageMode"], "bound_auto_backup")
            host_b.invoke("databento", value="dbk-rotated-on-host-b-123456")
            new_rev = host_b.app.status()["migration"]["lastCommittedRevision"]
            self.assertNotEqual(new_rev, final_rev)
            new_commit = json.loads(
                store.files[hm.REMOTE_COMMIT_LATEST].decode("utf-8")
            )
            self.assertEqual(new_commit["revision"], new_rev)
            ct = store.files[new_commit["age"]["path"]]
            decrypted = json.loads(hm.age_decrypt(ct, raw_identity).decode("utf-8"))
            self.assertEqual(
                decrypted["credentials"]["databento"], "dbk-rotated-on-host-b-123456"
            )

    def test_adjacent_migration_pubkey_only_upgrade_candidate_sync_and_cli_interop(
        self,
    ) -> None:
        """Exercise #311 reusable adjacent-version transform, pubkey-only upgrade, candidate lifecycle, & age CLI interop."""
        # 1) Legacy v1 payload lacking eq_mini_end / eq_daily_end (even with latest_ingested_day present!)
        # MUST keep continuous mode & empty end date, NEVER turning latest_ingested_day into user end date!
        v1_payload = {
            "ibkr": _synthetic_paper(),
            "databento": "dbk-legacy-v1-key-12345",
            "production": {
                **policy.DEFAULT,
                "databento": True,
                "eq_archive": True,
                "eq_mini": True,
                "eq_live": True,
                "eq_daily": True,
                "eq_start": "2023-06-01",
                "eq_unmetered": True,
                "eq_official": True,
                "primary": "v1-primary-folder-01",
                "backup": "v1-backup-folder-02",
                "latest_ingested_day": "2025-10-15",
            },
            "research_v4": {
                "colab_account_email": "research@example.invalid",
                "cu_budget_limit": "120",
                "low_cu_threshold": "15",
                "max_concurrent_sessions": 2,
                "consumed_cu": "42.5",
            },
        }
        v2 = hm.migrate_bundle_step(v1_payload, 1, 2)
        hm.validate_age_payload_v2(v2)
        self.assertEqual(v2["collection"]["eq_mini_end"], "")
        self.assertEqual(v2["collection"]["eq_mini_end_mode"], "continuous")
        self.assertEqual(v2["collection"]["eq_daily_end"], "")
        self.assertEqual(v2["collection"]["eq_daily_end_mode"], "continuous")
        self.assertNotIn("latest_ingested_day", v2["collection"])
        self.assertNotIn("consumed_cu", v2["research_v4"])

        # 2) Upgrade decision matrix: layout-only reuses ciphertext; schema change uses pubkey only;
        # missing local fields or revision conflict requires holder unlock!
        recip_a_id, recip_a = hm.generate_ephemeral_keypair(prefer_cli=True)
        fp_a = hm.recipient_fingerprint(recip_a)
        d_reuse = hm.plan_upgrade_encryption_action(
            from_layout_version=1,
            to_layout_version=2,
            from_payload_version=2,
            to_payload_version=2,
            committed_recipient_fingerprint=fp_a,
            target_recipient_fingerprint=fp_a,
            local_config_complete=True,
            local_revision="r1",
            committed_revision="r1",
        )
        self.assertEqual(d_reuse["action"], "reuse_ciphertext")
        self.assertEqual(d_reuse["verification_state"], "ciphertext_verified")

        d_pubkey = hm.plan_upgrade_encryption_action(
            from_layout_version=1,
            to_layout_version=2,
            from_payload_version=1,
            to_payload_version=2,
            committed_recipient_fingerprint=fp_a,
            target_recipient_fingerprint=fp_a,
            local_config_complete=True,
            local_revision="r1",
            committed_revision="r1",
        )
        self.assertEqual(d_pubkey["action"], "reencrypt_from_local_with_pubkey")
        self.assertFalse(d_pubkey["requires_private_key"])

        d_missing = hm.plan_upgrade_encryption_action(
            from_layout_version=1,
            to_layout_version=2,
            from_payload_version=1,
            to_payload_version=2,
            committed_recipient_fingerprint=fp_a,
            target_recipient_fingerprint=fp_a,
            local_config_complete=False,
            local_revision="r1",
            committed_revision="r1",
        )
        self.assertEqual(d_missing["action"], "require_holder_unlock")
        self.assertTrue(d_missing["preserve_old_service"])

        # 3) Public-key-only upgrade + local generate-and-sync candidate lifecycle (dry_run -> uploaded_verified -> active)
        host_up = self._new_host("upgrade-host")
        store = InMemoryDriveStore({"config/.keep": b"", "data/history/.keep": b""})
        setup_conf = _make_rclone_section("setup", "fertile-upgrade-folder-01")
        with store.patch():
            host_up.invoke("drive", profile=setup_conf)
            host_up.invoke("databento", value="dbk-before-upgrade-12345")
            host_up.invoke("age-bind", recipient=recip_a)
            old_commit = json.loads(
                store.files[hm.REMOTE_COMMIT_LATEST].decode("utf-8")
            )

            # Dry run writes NOTHING locally or to Drive!
            writes_before_dry = len(store.writes)
            dry_res = host_up.app.migration.upgrade_local_with_pubkey(
                batch_id="upg-batch-001",
                from_version=1,
                to_version=2,
                dry_run=True,
                local_payload_override=v1_payload,
            )
            self.assertTrue(dry_res["dry_run"])
            self.assertEqual(len(store.writes), writes_before_dry)

            # Real candidate generation: immediately syncs to candidate path & readback-verifies,
            # status is uploaded_verified, while REMOTE_COMMIT_LATEST still points to old generation!
            cand = host_up.app.migration.upgrade_local_with_pubkey(
                batch_id="upg-batch-001",
                from_version=1,
                to_version=2,
                dry_run=False,
                local_payload_override=v1_payload,
            )
            self.assertEqual(cand["state"], "uploaded_verified")
            self.assertEqual(
                json.loads(store.files[hm.REMOTE_COMMIT_LATEST].decode("utf-8"))[
                    "revision"
                ],
                old_commit["revision"],
                "candidate must NOT replace latest commit pointer before batch commit",
            )

            # Commit batch -> promotes candidate atomically via single commit pointer!
            commit = host_up.app.migration.commit_candidate_batch(
                "upg-batch-001", cand["revision"]
            )
            self.assertEqual(commit["state"], "active")
            self.assertEqual(commit["verification_state"], "ciphertext_verified")
            self.assertEqual(
                json.loads(store.files[hm.REMOTE_COMMIT_LATEST].decode("utf-8"))[
                    "revision"
                ],
                cand["revision"],
            )

            # Independent empty host decrypts the pubkey-only upgraded snapshot with disposable private key!
            empty_c = self._new_host("empty-host-c")
            empty_c.invoke("drive", profile=setup_conf)
            prev = empty_c.invoke("age-unlock-preview", identity=recip_a_id)["preview"]
            done = empty_c.invoke(
                "age-unlock-apply",
                ticket=prev["ticket"],
                confirm_overwrite=False,
                confirm_takeover_isolated=True,
            )["unlock"]
            self.assertEqual(done["verification_state"], "decrypt_restore_verified")
            self.assertEqual(
                read(empty_c.app.config.databento).decode(), "dbk-legacy-v1-key-12345"
            )

        # 4) Verify Python age v1 <-> real `age` CLI interoperability when `age` is installed
        if shutil.which("age") and shutil.which("age-keygen"):
            sample = b"fertile-age-cli-interop-payload-" * 100
            ct_py = hm.age_encrypt(sample, recip_a, use_cli=False)
            self.assertEqual(hm.age_decrypt(ct_py, recip_a_id, use_cli=True), sample)
            ct_cli = hm.age_encrypt(sample, recip_a, use_cli=True)
            self.assertEqual(hm.age_decrypt(ct_cli, recip_a_id, use_cli=False), sample)

    def test_fault_injection_conflicts_offline_retry_revocation_and_leaks(self) -> None:
        """Exercise all required failure modes & protections from #313 Section 4."""
        host_a = self._new_host("fault-host-a")
        store = InMemoryDriveStore({"config/.keep": b"", "data/history/.keep": b""})
        setup_conf = _make_rclone_section("setup", "fertile-fault-folder-01")
        id_a, pub_a = hm.generate_ephemeral_keypair(prefer_cli=True)
        id_wrong, _ = hm.generate_ephemeral_keypair(prefer_cli=True)

        with store.patch():
            host_a.invoke("drive", profile=setup_conf)
            host_a.invoke("databento", value="dbk-initial-123456")
            host_a.invoke("theta", value="thk-to-be-revoked-123")
            # Pasting secret key into age-bind rejected server-side too!
            with self.assertRaisesRegex(Refused, "age_secret_key_rejected"):
                host_a.invoke("age-bind", recipient=id_a)
            host_a.invoke("age-bind", recipient=pub_a)
            rev_good = host_a.app.status()["migration"]["lastCommittedRevision"]
            # Save snapshot of rev_good commit pointer & immutable batch objects before revoking theta
            good_commit_bytes = store.files[hm.REMOTE_COMMIT_LATEST]
            good_commit = json.loads(good_commit_bytes.decode("utf-8"))
            good_ct_path = good_commit["age"]["path"]
            good_ct_bytes = store.files[good_ct_path]

            # 1) Offline outage during save -> persists pending_sync, keeps previous commit intact -> retry succeeds
            store.fail_mode = "offline"
            host_a.invoke("databento", value="dbk-offline-update-99")
            st_off = host_a.app.status()["migration"]
            self.assertEqual(st_off["syncState"], "pending_sync")
            self.assertTrue(st_off["hasPendingSync"])
            self.assertEqual(store.files[hm.REMOTE_COMMIT_LATEST], good_commit_bytes)
            store.fail_mode = None
            retry_res = host_a.invoke("age-retry-sync")["sync"]
            self.assertTrue(retry_res["synced"])
            self.assertEqual(retry_res["state"], "active")
            rev_after_retry = host_a.app.status()["migration"]["lastCommittedRevision"]
            self.assertNotEqual(rev_after_retry, rev_good)

            # 2) Readback mismatch (silent Drive corruption) preserves previous committed commit pointer!
            prev_commit = store.files[hm.REMOTE_COMMIT_LATEST]
            store.fail_mode = "corrupt_readback"
            host_a.invoke("databento", value="dbk-corrupt-upload-11")
            self.assertEqual(
                host_a.app.status()["migration"]["lastSyncError"],
                "drive_readback_mismatch",
            )
            self.assertEqual(store.files[hm.REMOTE_COMMIT_LATEST], prev_commit)
            store.fail_mode = None
            host_a.invoke("age-retry-sync")

            # 3) Dual-host concurrent conflict: another host advances Drive -> Host A blocked with remote_conflict
            fake_other_commit = json.loads(
                store.files[hm.REMOTE_COMMIT_LATEST].decode("utf-8")
            )
            fake_other_commit["revision"] = "rev-other-host-9999"
            fake_other_commit["generation"] = int(fake_other_commit["generation"]) + 5
            fake_other_commit["publisher"] = {
                "publisher_id": "pub-other-host-9999",
                "signature": "sig-other-host-9999",
            }
            store.files[hm.REMOTE_COMMIT_LATEST] = json.dumps(fake_other_commit).encode(
                "utf-8"
            )
            with self.assertRaisesRegex(Refused, "remote_conflict"):
                host_a.invoke("databento", value="dbk-conflict-attempt-1")
            self.assertEqual(host_a.app.status()["migration"]["syncState"], "conflict")
            # Restore consistent remote commit for subsequent unlock tests
            store.files[hm.REMOTE_COMMIT_LATEST] = good_commit_bytes
            store.files[good_ct_path] = good_ct_bytes

            # 4) Target Host B fault checks: wrong key, corrupted ciphertext, incompatible version, existing config diff
            host_b = self._new_host("fault-host-b")
            host_b.invoke("drive", profile=setup_conf)
            step1_plain = host_b.app.migration.load_plain_config()

            # Wrong private key -> recipient_mismatch, Step 1 plain config untouched!
            with self.assertRaisesRegex(Refused, "recipient_mismatch"):
                host_b.invoke("age-unlock-preview", identity=id_wrong)
            self.assertEqual(host_b.app.migration.load_plain_config(), step1_plain)

            # Corrupted ciphertext -> ciphertext_corrupted, Step 1 untouched!
            store.files[good_ct_path] = good_ct_bytes[:-1] + bytes(
                [good_ct_bytes[-1] ^ 0xFF]
            )
            with self.assertRaisesRegex(Refused, "ciphertext_corrupted"):
                host_b.invoke("age-unlock-preview", identity=id_a)
            store.files[good_ct_path] = good_ct_bytes

            # Incompatible version -> version_incompatible
            bad_ver = json.loads(good_commit_bytes.decode("utf-8"))
            bad_ver["payload_version"] = 99
            store.files[hm.REMOTE_COMMIT_LATEST] = json.dumps(bad_ver).encode("utf-8")
            with self.assertRaisesRegex(Refused, "version_incompatible"):
                host_b.invoke("age-unlock-preview", identity=id_a)
            store.files[hm.REMOTE_COMMIT_LATEST] = good_commit_bytes

            # Pending-unlock host MUST block business writes (Finding #4: zero remote writes before unlock!)
            with self.assertRaisesRegex(Refused, "migration_unlock_required"):
                host_b.invoke("databento", value="dbk-existing-local-val")
            # Existing local config on disk (pre-existing prior to unlock) -> requires diff preview & explicit confirm_overwrite=True!
            host_b.app.config.save({"databento": "dbk-existing-local-val"})
            prev_existing = host_b.invoke("age-unlock-preview", identity=id_a)[
                "preview"
            ]
            self.assertTrue(prev_existing["existing_config_present"])
            self.assertTrue(prev_existing["diff"])
            with self.assertRaisesRegex(Refused, "overwrite_confirmation_required"):
                host_b.invoke(
                    "age-unlock-apply",
                    ticket=prev_existing["ticket"],
                    confirm_overwrite=False,
                    confirm_takeover_isolated=True,
                )
            # Re-preview and confirm overwrite=True
            prev_existing2 = host_b.invoke("age-unlock-preview", identity=id_a)[
                "preview"
            ]
            host_b.invoke(
                "age-unlock-apply",
                ticket=prev_existing2["ticket"],
                confirm_overwrite=True,
                confirm_takeover_isolated=True,
            )
            self.assertEqual(
                read(host_b.app.config.databento).decode(), "dbk-initial-123456"
            )

            # 5) Credential revocation prevents an older snapshot from resurrecting the revoked key!
            host_b.invoke_holder("remove-credential", confirm=True, source="theta")
            self.assertFalse(host_b.app.config.theta.exists())
            self.assertIn(
                "theta", host_b.app.status()["migration"]["revokedCredentials"]
            )
            # Restoring older good_commit_bytes (which had theta) must NOT resurrect revoked theta!
            store.files[hm.REMOTE_COMMIT_LATEST] = good_commit_bytes
            store.files[good_ct_path] = good_ct_bytes
            prev_rev = host_b.invoke("age-unlock-preview", identity=id_a)["preview"]
            host_b.invoke(
                "age-unlock-apply",
                ticket=prev_rev["ticket"],
                confirm_overwrite=True,
                confirm_takeover_isolated=True,
            )
            self.assertFalse(
                host_b.app.config.theta.exists(),
                "revoked credential must never be resurrected",
            )

            # 6) Missing subdir permission & missing snapshot report (never fakes defaults!)
            empty_store = InMemoryDriveStore({"data/history/.keep": b""})
            host_e = self._new_host("missing-snap-host")
            with empty_store.patch():
                probe_empty = host_e.invoke("drive", profile=setup_conf)[
                    "migrationProbe"
                ]
                self.assertFalse(probe_empty["has_age_snapshot"])
                self.assertIsNotNone(probe_empty["missing_snapshot_report"])
                self.assertTrue(
                    probe_empty["missing_snapshot_report"]["unrestorable_items"]
                )
                empty_store.fail_mode = "permission_denied"
                with self.assertRaisesRegex(Refused, "drive_permission_denied"):
                    host_e.invoke("migration-probe")

            # 7) Sensitive leak guard blocks raw IBKR account, password, refresh_token, age secret in plain config
            for bad_plain in (
                {"risk_limits": {"acct": _synthetic_paper()["account"]}},
                {"risk_rules": {"password": "should-never-pass"}},
                {"notification_rules": {"raw": '{"refresh_token":"tok"}'}},
                {"risk_rules": {"leak": id_a}},
            ):
                with self.assertRaisesRegex(Refused, "sensitive_leak_blocked"):
                    hm.assert_no_sensitive_leaks(bad_plain)

    def test_finding_6_atomic_commit_interrupt_auto_resume_stale_retry_and_legacy_tear(
        self,
    ) -> None:
        """Finding #6: single commit pointer prevents cross-batch tearing, monitor/startup auto-resumes, stale retry blocked, torn legacy drive rejected."""
        host_a = self._new_host("f6-host-a")
        store = InMemoryDriveStore({"config/.keep": b"", "data/history/.keep": b""})
        setup_conf = _make_rclone_section("setup", "fertile-f6-folder-01")
        id_a, pub_a = hm.generate_ephemeral_keypair(prefer_cli=True)

        with store.patch():
            host_a.invoke("drive", profile=setup_conf)
            host_a.invoke("databento", value="dbk-f6-batch1-key")
            host_a.invoke(
                "plain-config-save",
                value={"risk_rules": {"max_drawdown_pct": "12.5"}},
            )
            host_a.invoke("age-bind", recipient=pub_a)
            batch1_id = host_a.app.status()["migration"]["lastCommittedBatchId"]
            batch1_commit = json.loads(
                store.files[hm.REMOTE_COMMIT_LATEST].decode("utf-8")
            )
            self.assertEqual(batch1_commit["batch_id"], batch1_id)
            self.assertNotIn(hm.REMOTE_PLAIN_LATEST, store.files)
            self.assertNotIn(hm.REMOTE_AGE_LATEST, store.files)

            # 1) Change risk from 12.5 -> 9.5, interrupt BEFORE writing age.bin!
            store.fail_on_write_suffix = "/age.bin"
            host_a.invoke(
                "plain-config-save",
                value={"risk_rules": {"max_drawdown_pct": "9.5"}},
            )
            self.assertEqual(
                host_a.app.status()["migration"]["syncState"], "pending_sync"
            )
            self.assertTrue(host_a.app.status()["migration"]["hasPendingSync"])
            pending_95 = host_a.app.migration.load_pending_sync()
            self.assertIsNotNone(pending_95)
            # Commit pointer STILL atomically points to batch1 (12.5)!
            self.assertEqual(
                json.loads(store.files[hm.REMOTE_COMMIT_LATEST].decode("utf-8"))[
                    "batch_id"
                ],
                batch1_id,
            )

            # Empty Host B reads ONLY complete batch1 (12.5 + matching batch1 age), NEVER 9.5 + old age!
            store.fail_on_write_suffix = None
            host_b = self._new_host("f6-empty-b")
            probe_b = host_b.invoke("drive", profile=setup_conf)["migrationProbe"]
            self.assertEqual(probe_b["plain_restored"]["batch_id"], batch1_id)
            self.assertEqual(
                host_b.app.migration.load_plain_config()["risk_rules"][
                    "max_drawdown_pct"
                ],
                "12.5",
            )
            prev_b = host_b.invoke("age-unlock-preview", identity=id_a)["preview"]
            self.assertEqual(prev_b["batch_id"], batch1_id)
            done_b = host_b.invoke(
                "age-unlock-apply",
                ticket=prev_b["ticket"],
                confirm_overwrite=False,
                confirm_takeover_isolated=True,
            )["unlock"]
            self.assertEqual(done_b["batch_id"], batch1_id)
            self.assertEqual(
                host_b.app.strategy.subaccounts.export_business_risk_and_bindings()[
                    "risk_rules"
                ]["max_drawdown_pct"],
                "12.5",
            )

            # 2) Interrupt right before commit.json as well -> still leaves batch1 intact
            store.fail_on_write_suffix = hm.REMOTE_COMMIT_LATEST
            host_a.app.monitor()
            self.assertEqual(
                host_a.app.status()["migration"]["syncState"], "pending_sync"
            )
            self.assertEqual(
                json.loads(store.files[hm.REMOTE_COMMIT_LATEST].decode("utf-8"))[
                    "batch_id"
                ],
                batch1_id,
            )

            # 3) Network recovers -> background Console.monitor() AUTOMATICALLY resumes & commits 9.5 (no manual button!)
            store.fail_on_write_suffix = None
            host_a.app.monitor()
            st_resumed = host_a.app.status()["migration"]
            self.assertEqual(st_resumed["syncState"], "active")
            self.assertFalse(st_resumed["hasPendingSync"])
            batch2_commit = json.loads(
                store.files[hm.REMOTE_COMMIT_LATEST].decode("utf-8")
            )
            self.assertNotEqual(batch2_commit["batch_id"], batch1_id)
            batch2_plain = json.loads(
                store.files[batch2_commit["plain"]["path"]].decode("utf-8")
            )
            self.assertEqual(batch2_plain["risk_rules"]["max_drawdown_pct"], "9.5")

            # 4) Offline mutation (8.5) -> process restart (new Console) after network recovers -> startup auto-resumes!
            store.fail_mode = "offline"
            host_a.invoke(
                "plain-config-save",
                value={"risk_rules": {"max_drawdown_pct": "8.5"}},
            )
            stale_pending_85 = host_a.app.migration.load_pending_sync()
            assert stale_pending_85 is not None
            # Keep a copy of the staged files for delayed-stale-retry verification below
            staged_dir = host_a.app.migration.candidates_dir
            saved_staged_85 = {
                k: read(staged_dir / stale_pending_85[k], hm.MAX_AGE_BYTES)
                for k in ("plain_stage", "age_stage", "meta_stage")
            }
            self.assertEqual(
                host_a.app.status()["migration"]["syncState"], "pending_sync"
            )
            store.fail_mode = None
            restarted_a = Console(host_a.root, host_a.release)
            self.assertEqual(restarted_a.status()["migration"]["syncState"], "active")
            self.assertFalse(restarted_a.status()["migration"]["hasPendingSync"])
            commit_85 = json.loads(store.files[hm.REMOTE_COMMIT_LATEST].decode("utf-8"))
            self.assertEqual(
                json.loads(store.files[commit_85["plain"]["path"]].decode("utf-8"))[
                    "risk_rules"
                ]["max_drawdown_pct"],
                "8.5",
            )

            # 5) Commit newer 8.0 batch -> delayed stale retry of 8.5 MUST be rejected as superseded and NEVER overwrite 8.0!
            restarted_session = restarted_a.authenticate("login", host_a.key)
            restarted_a.dispatch(
                "plain-config-save",
                {"value": {"risk_rules": {"max_drawdown_pct": "8.0"}}},
                restarted_a.config.revision(),
                restarted_session,
            )
            commit_80_bytes = store.files[hm.REMOTE_COMMIT_LATEST]
            commit_80 = json.loads(commit_80_bytes.decode("utf-8"))
            for k, raw_bytes in saved_staged_85.items():
                write(staged_dir / stale_pending_85[k], raw_bytes)
            superseded_res = restarted_a.migration._execute_pending_sync(
                stale_pending_85
            )
            self.assertEqual(superseded_res["state"], "superseded")
            self.assertFalse(superseded_res["synced"])
            self.assertEqual(store.files[hm.REMOTE_COMMIT_LATEST], commit_80_bytes)
            self.assertEqual(
                json.loads(store.files[commit_80["plain"]["path"]].decode("utf-8"))[
                    "risk_rules"
                ]["max_drawdown_pct"],
                "8.0",
            )

            # 6) Legacy dual-latest.json torn drive (no commit.json, mismatched batch_id) -> explicitly rejected!
            torn_store = InMemoryDriveStore(
                {"config/.keep": b"", "data/history/.keep": b""}
            )
            batch1_plain_bytes = store.files[batch1_commit["plain"]["path"]]
            batch1_meta_bytes = store.files[batch1_commit["age"]["meta_path"]]
            batch1_age_bytes = store.files[batch1_commit["age"]["path"]]
            batch2_plain_bytes = store.files[batch2_commit["plain"]["path"]]
            # Put batch2 plain (9.5) with batch1 age meta (12.5) on a legacy drive with no commit.json!
            torn_store.files[hm.REMOTE_PLAIN_LATEST] = batch2_plain_bytes
            torn_store.files[hm.REMOTE_AGE_LATEST] = batch1_meta_bytes
            torn_store.files[
                f"{hm.REMOTE_AGE_REV_PREFIX}/{batch1_commit['revision']}.age"
            ] = batch1_age_bytes
            host_torn = self._new_host("f6-torn-legacy-host")
            with torn_store.patch():
                with self.assertRaisesRegex(Refused, "cross_batch_inconsistent"):
                    host_torn.invoke("drive", profile=setup_conf)
                with self.assertRaisesRegex(Refused, "cross_batch_inconsistent"):
                    host_torn.invoke("age-unlock-preview", identity=id_a)
            # When legacy dual-latest pointers DO match same batch_id, legacy drive still restores cleanly
            torn_store.files[hm.REMOTE_PLAIN_LATEST] = batch1_plain_bytes
            host_legacy_ok = self._new_host("f6-legacy-ok-host")
            with torn_store.patch():
                probe_ok = host_legacy_ok.invoke("drive", profile=setup_conf)[
                    "migrationProbe"
                ]
                self.assertEqual(probe_ok["plain_restored"]["batch_id"], batch1_id)

    def test_finding_6_apply_age_unlock_rechecks_remote_and_rejects_stale_preview(
        self,
    ) -> None:
        """Finding #6: apply_age_unlock MUST re-read remote commit.json and reject stale preview when remote changed."""
        host_a = self._new_host("f6-preview-a")
        host_b = self._new_host("f6-preview-b")
        store = InMemoryDriveStore({"config/.keep": b"", "data/history/.keep": b""})
        setup_conf = _make_rclone_section("setup", "fertile-f6-preview-01")
        id_a, pub_a = hm.generate_ephemeral_keypair(prefer_cli=True)

        with store.patch():
            host_a.invoke("drive", profile=setup_conf)
            host_a.invoke("databento", value="dbk-preview-v1")
            base_prod = dict(
                policy.DEFAULT,
                databento=True,
                databento_license="private-equities",
                eq_archive=True,
                eq_mini_mode="live_and_history",
                eq_mini_start="2024-06-01",
                eq_mini_end="2025-12-31",
                eq_mini_end_mode="fixed",
                budget_gib=64,
                primary="hist-primary-folder-11",
            )
            host_a.invoke("production", value=base_prod)
            host_a.invoke("age-bind", recipient=pub_a)
            batch1_id = host_a.app.status()["migration"]["lastCommittedBatchId"]

            # Host B imports & previews batch 1
            host_b.invoke("drive", profile=setup_conf)
            prev1 = host_b.invoke("age-unlock-preview", identity=id_a)["preview"]
            self.assertEqual(prev1["batch_id"], batch1_id)

            # Before Host B confirms, Host A commits batch 2 with updated collection settings!
            host_a.invoke(
                "production",
                value=dict(
                    base_prod,
                    eq_mini_end="2025-11-30",
                    budget_gib=128,
                ),
            )
            batch2_id = host_a.app.status()["migration"]["lastCommittedBatchId"]
            self.assertNotEqual(batch2_id, batch1_id)

            # Host B tries to confirm stale preview ticket -> MUST BE REJECTED with remote_changed_refresh_preview!
            with self.assertRaises(Refused) as ctx:
                host_b.invoke(
                    "age-unlock-apply",
                    ticket=prev1["ticket"],
                    confirm_overwrite=False,
                    confirm_takeover_isolated=True,
                )
            self.assertEqual(str(ctx.exception), "remote_changed_refresh_preview")
            self.assertEqual(ctx.exception.current_state["remote_batch_id"], batch2_id)
            self.assertEqual(ctx.exception.current_state["preview_batch_id"], batch1_id)
            # Stale batch1 was NOT applied to Host B!
            self.assertFalse(host_b.app.config.production.exists())

            # Host B refreshes preview -> gets batch 2 -> confirm succeeds and applies batch 2!
            prev2 = host_b.invoke("age-unlock-preview", identity=id_a)["preview"]
            self.assertEqual(prev2["batch_id"], batch2_id)
            done2 = host_b.invoke(
                "age-unlock-apply",
                ticket=prev2["ticket"],
                confirm_overwrite=False,
                confirm_takeover_isolated=True,
            )["unlock"]
            self.assertEqual(done2["batch_id"], batch2_id)
            b_prod = policy.current(host_b.app.config)
            self.assertEqual(b_prod["eq_mini_end"], "2025-11-30")
            self.assertEqual(b_prod["budget_gib"], 128)

    def test_finding_9_real_business_stores_consumer_plans_colab_ledger_and_3layer_takeover(
        self,
    ) -> None:
        """Finding #9: real business store bidirectional sync, materialized consumer request plans, Colab ledger check, #308 gate, and 3-layer takeover_verify."""
        import sqlite3

        host_a = self._new_host("f9-host-a")
        host_b = self._new_host("f9-host-b")
        store = InMemoryDriveStore(
            {
                "config/.keep": b"",
                "data/history/.keep": b"",
                "data/universe/.keep": b"",
                "strategies/.keep": b"",
            }
        )
        setup_conf = _make_rclone_section("setup", "fertile-f9-common-root")
        research_conf = "".join(
            [
                _make_rclone_section(
                    "research-dev", "f9-research-dev-folder-01", scope="drive.readonly"
                ),
                _make_rclone_section(
                    "research-in", "f9-research-in-folder-02", scope="drive.readonly"
                ),
                _make_rclone_section(
                    "research-out", "f9-research-out-folder-03", scope="drive.file"
                ),
            ]
        )
        id_a, pub_a = hm.generate_ephemeral_keypair(prefer_cli=True)
        raw_id_a = [
            line.strip()
            for line in id_a.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ][0]

        with store.patch():
            host_a.invoke("drive", profile=setup_conf)
            write(host_a.app.research_manager.drive, research_conf.encode("utf-8"))
            host_a.invoke("ibkr-channel", channel="paper", value=_synthetic_paper())
            host_a.invoke("ibkr-channel", channel="live", value=_synthetic_live())
            host_a.invoke("databento", value="dbk-f9-real-consumer-key")
            host_a.invoke("theta", value="thk-f9-real-consumer-key")
            smtp_draft = {
                "host": "smtp.example.invalid",
                "port": 587,
                "tls": "starttls",
                "from": "alerts@example.invalid",
                "to": "owner@example.invalid",
                "username": "alerts-user",
                "password": "smtp-f9-secret-value",
            }
            host_a.app.mail.apply({"operation": "save", "account": smtp_draft})

            # Mutate risk limits & strategy bindings through REAL business storage entry points on Host A!
            host_a.app.strategy.subaccounts.update_risk_policies(
                risk_rules={"max_drawdown_pct": "12.5", "halt_on_slippage_bps": 25},
                risk_limits={"max_notional_usd": "50000", "max_daily_loss_usd": "2000"},
            )
            host_a.app.strategy.subaccounts.upsert_strategy_binding(
                account_ref="ent-paper-01",
                environment="paper",
                sub_account_id="sub_alpha",
                strategy_id="strat_spy",
                strategy_version="v2.4",
                strategy_digest="dig-spy-24",
                binding_revision=3,
                allocated_capital="25000",
                risk_profile_id="rp-core",
                risk_profile_version=2,
                risk_profile_digest="rp-dig-2",
            )

            # Configure #310 collection parameters (with equity definitions so live.schemas is materialized!)
            prod_cfg = dict(
                policy.DEFAULT,
                asset_sources={
                    "option": "thetadata",
                    "indi": "ibkr",
                    "equity": "databento",
                    "futures": "",
                },
                databento=True,
                databento_license="private-equities",
                eq_archive=True,
                eq_mini=True,
                eq_mini_mode="live_and_history",
                eq_mini_start="2024-06-01",
                eq_mini_end="2025-12-31",
                eq_mini_end_mode="fixed",
                eq_live=True,
                eq_daily=True,
                eq_daily_start="2020-01-02",
                eq_daily_end="",
                eq_daily_end_mode="continuous",
                eq_tick_trades_mode="off",
                eq_tick_mbp1_mode="off",
                eq_l1=False,
                eq_unmetered=True,
                eq_official=False,
                eq_definitions="AAPL,XNAS,stock,2020-01-02,,1710000000000000000,d1",
                theta="pro",
                theta_license="private-options",
                archive_theta=True,
                theta_history_start="2023-06-01",
                theta_history_end="2025-12-31",
                theta_history_end_mode="fixed",
                theta_items={
                    "chain": {"enabled": True},
                    "daily_oi": {"enabled": True},
                    "minute_ohlcv": {"enabled": True},
                    "historical_trade_quote": {"enabled": True},
                    "eod_greeks": {"enabled": True},
                    "minute_greeks": {"enabled": True},
                    "live_trades": {"enabled": False},
                },
                ib=True,
                ib_license="private-underlying",
                archive_ib=True,
                ib_indi_enabled=True,
                ib_indi_live=True,
                ib_indi_history=True,
                ib_indi_history_start="2024-01-02",
                ib_futures_enabled=False,
                ib_lines=80,
                ib_reserve=10,
                budget_gib=96,
                primary="hist-primary-folder-11",
            )
            host_a.invoke("production", value=prod_cfg)

            with patch.object(
                host_a.app.research_manager, "validate", return_value=None
            ):
                host_a.invoke(
                    "research-save",
                    key=host_a.key,
                    email="research@example.invalid",
                    drive="",
                    budget="120",
                    threshold="15",
                    sessions=2,
                    authorization=True,
                    policy="",
                )
            host_a.invoke("age-bind", recipient=pub_a)
            exported_rclone = json.dumps(
                export_migration_rclone_json(host_a.app.config)
            )

            # ---- Empty Host B restores via formal 2-step flow ----
            step1 = host_b.invoke("drive", profile=exported_rclone)
            self.assertTrue(step1["migrationProbe"]["has_age_snapshot"])
            prev = host_b.invoke("age-unlock-preview", identity=raw_id_a)["preview"]
            done = host_b.invoke(
                "age-unlock-apply",
                ticket=prev["ticket"],
                confirm_overwrite=False,
                confirm_takeover_isolated=True,
            )["unlock"]
            self.assertEqual(done["verification_state"], "decrypt_restore_verified")

            # 1) Verify REAL business storage for risk limits & pending restored bindings on Host B!
            b_biz = host_b.app.strategy.subaccounts.export_business_risk_and_bindings()
            self.assertTrue(b_biz["risk_store_present"])
            self.assertTrue(b_biz["pending_bindings_store_present"])
            # Host MUST NOT fabricate simplified subaccounts.sqlite3; Finance owns ledger DDL!
            self.assertFalse(b_biz["subaccounts_db_present"])
            self.assertFalse(host_b.app.strategy.subaccounts.path.exists())
            self.assertEqual(b_biz["ledger_status"], "not_initialized")
            self.assertTrue(b_biz["ledger_healthy"])
            self.assertEqual(b_biz["pending_association_count"], 1)
            self.assertEqual(b_biz["risk_rules"]["max_drawdown_pct"], "12.5")
            self.assertEqual(b_biz["risk_limits"]["max_notional_usd"], "50000")
            self.assertEqual(len(b_biz["strategy_bindings"]), 1)
            b0 = b_biz["strategy_bindings"][0]
            self.assertEqual(b0["account_ref"], "ent-paper-01")
            self.assertEqual(b0["strategy_id"], "strat_spy")
            self.assertEqual(b0["strategy_version"], "v2.4")
            self.assertEqual(b0["binding_revision"], 3)
            self.assertEqual(b0["status"], "pending_broker_association")
            self.assertEqual(b0["execution_mode"], "signal_only")
            self.assertFalse(b0["execution_enabled"])
            self.assertEqual(b0["capital_verification"], "pending_broker_verification")
            pending_file = host_b.app.strategy.subaccounts.pending_bindings_path
            self.assertTrue(pending_file.is_file())
            self.assertEqual(pending_file.stat().st_mode & 0o777, 0o600)

            # 2) Verify ACTUAL materialized consumer request plans on disk (equities.json, options.json, history.conf)!
            prod_dir = host_b.app.config.directory / "production"
            eq_doc = json.loads(read(prod_dir / "equities.json").decode("utf-8"))
            self.assertEqual(eq_doc["history_end"], {"mini": "2025-12-31"})
            self.assertEqual(
                eq_doc["history_end_mode"], {"mini": "fixed", "daily": "continuous"}
            )
            self.assertEqual(eq_doc["live"]["schemas"], ["ohlcv-1m"])
            self.assertEqual(eq_doc["ticks"], {"trades": "off", "mbp1": "off"})

            opt_doc = json.loads(read(prod_dir / "options.json").decode("utf-8"))
            self.assertEqual(opt_doc["tier"], "pro")
            self.assertEqual(opt_doc["history_end"], "2025-12-31")
            self.assertEqual(opt_doc["history_end_mode"], "fixed")
            self.assertFalse(opt_doc["items"]["live_trades"]["enabled"])
            self.assertTrue(opt_doc["items"]["minute_ohlcv"]["enabled"])

            self.assertTrue((prod_dir / "history.conf").is_file())
            self.assertNotIn(b"type = crypt", read(prod_dir / "history.conf"))

            # 3) Verify ACTUAL Colab v4 profile + ledger reconciliation check!
            b_res_prof = host_b.app.research_manager.profile()
            self.assertEqual(b_res_prof["cu_budget_limit"], "120")
            self.assertEqual(b_res_prof["low_cu_threshold"], "15")
            self.assertEqual(b_res_prof["max_concurrent_sessions"], 2)
            # Seed an open/in-flight Colab session in ledger to verify takeover_verify checks real ledger!
            private_dir(host_b.app.research_manager.state)
            with sqlite3.connect(
                host_b.app.research_manager.state / "colab_sessions.sqlite"
            ) as db:
                db.execute(
                    "CREATE TABLE colab_sessions (session_id TEXT PRIMARY KEY, stopped_at TEXT)"
                )
                db.execute(
                    "INSERT INTO colab_sessions VALUES ('sess-inflight-1', NULL)"
                )
                db.commit()

            # 4) Verify 3-layer takeover-verify strictly distinguishes files_restored, format_migration, business_effective!
            report = host_b.invoke("takeover-verify")["takeover"]
            self.assertTrue(report["files_restored"]["verified"])
            self.assertTrue(report["files_restored"]["plain_restored"])
            self.assertTrue(report["files_restored"]["age_decrypted"])
            self.assertEqual(report["format_migration"]["status"], "not_required")
            self.assertEqual(
                report["format_migration"]["history_encryption"], "plaintext"
            )

            biz_eff = report["business_effective"]
            self.assertEqual(biz_eff["overall"], "partial_pending_verification")
            self.assertTrue(biz_eff["collection"]["materialized"])
            self.assertTrue(biz_eff["collection"]["plan_matches_config"])
            self.assertEqual(biz_eff["collection"]["mismatches"], [])
            self.assertEqual(
                biz_eff["collection"]["databento_plan"]["mini_history_end"],
                "2025-12-31",
            )
            self.assertEqual(
                biz_eff["collection"]["databento_plan"]["daily_history_end_mode"],
                "continuous",
            )
            self.assertEqual(
                biz_eff["collection"]["databento_plan"]["live_schemas"], ["ohlcv-1m"]
            )
            self.assertEqual(
                biz_eff["collection"]["thetadata_plan"]["history_end"], "2025-12-31"
            )
            self.assertTrue(biz_eff["risk_and_bindings"]["matches_plain_config"])
            self.assertEqual(biz_eff["risk_and_bindings"]["strategy_bindings_count"], 1)
            self.assertEqual(
                biz_eff["risk_and_bindings"]["association_status"],
                "pending_broker_association",
            )
            self.assertTrue(
                biz_eff["risk_and_bindings"]["capital_verification_pending"]
            )
            self.assertTrue(biz_eff["risk_and_bindings"]["ledger_healthy"])
            self.assertTrue(
                any(
                    "策略绑定待券商建账" in item
                    for item in report["pending_verification"]
                )
            )
            # Colab in-flight session detected -> ledger_reconciled MUST be False & dispatcher paused!
            self.assertTrue(biz_eff["research_v4"]["dispatcher_paused"])
            self.assertFalse(biz_eff["research_v4"]["ledger_reconciled"])
            self.assertEqual(
                biz_eff["research_v4"]["ledger_counters"]["active_colab_sessions"], 1
            )
            self.assertIn(
                "in_flight_or_ledger_unreconciled",
                biz_eff["research_v4"]["pending_reasons"],
            )
            # #308 trade authorization strictly OFF & gated!
            self.assertTrue(biz_eff["trading_authorization"]["all_execution_blocked"])
            self.assertFalse(biz_eff["trading_authorization"]["paper_armed"])
            self.assertFalse(biz_eff["trading_authorization"]["live_armed"])
            self.assertFalse(
                biz_eff["trading_authorization"]["paper_persistent_enabled"]
            )
            self.assertFalse(
                biz_eff["trading_authorization"]["live_persistent_enabled"]
            )
            self.assertFalse(report["live_trading_auto_enabled"])
            self.assertFalse(report["dispatch_auto_enabled"])

    @staticmethod
    def _load_finance_coordinator_cls():
        """Import real Finance SubAccountCoordinator when mounted, else return 100%-isomorphic DDL fixture."""
        import sqlite3

        finance_py = REPO / "finance/python"
        if finance_py.is_dir() and str(finance_py) not in sys.path:
            sys.path.insert(0, str(finance_py))
        try:
            from fertile_finance.runtime.subaccount_coordinator import (  # type: ignore[import-not-found]
                SubAccountCoordinator,
            )

            return SubAccountCoordinator, True
        except ImportError:
            pass

        class _IsomorphicFinanceCoordinator:
            """100%-isomorphic DDL fixture matching Finance subaccount_risk.py + subaccount_coordinator.py."""

            def __init__(
                self, db_path: Path | str, *, reset_execution_on_startup: bool = True
            ) -> None:
                self.db_path = Path(db_path)
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(
                    self.db_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
                )
                os.fchmod(fd, 0o600)
                os.close(fd)
                self._conn = sqlite3.connect(self.db_path)
                self._conn.execute("PRAGMA foreign_keys=ON")
                self._conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS entity_accounts (
                        account_id TEXT PRIMARY KEY,
                        environment TEXT NOT NULL,
                        currency TEXT NOT NULL,
                        verified_capital TEXT NOT NULL,
                        unallocated_cash TEXT NOT NULL,
                        execution_enabled INTEGER NOT NULL DEFAULT 0,
                        risk_profile_id TEXT,
                        risk_profile_version INTEGER,
                        risk_profile_digest TEXT,
                        equity_peak TEXT NOT NULL,
                        day_key TEXT NOT NULL,
                        day_start_equity TEXT NOT NULL,
                        reconciliation_clean INTEGER NOT NULL DEFAULT 1,
                        reconciliation_reason TEXT,
                        external_quarantined INTEGER NOT NULL DEFAULT 0,
                        updated_ns INTEGER NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS virtual_sub_accounts (
                        account_id TEXT NOT NULL,
                        sub_account_id TEXT NOT NULL,
                        strategy_version_ref TEXT,
                        risk_profile_id TEXT,
                        risk_profile_version INTEGER,
                        risk_profile_digest TEXT,
                        allocated_capital TEXT NOT NULL,
                        available_cash TEXT NOT NULL,
                        reserved_cash TEXT NOT NULL,
                        realized_pnl TEXT NOT NULL,
                        gross_realized_pnl TEXT NOT NULL,
                        fees_paid TEXT NOT NULL,
                        execution_enabled INTEGER NOT NULL DEFAULT 0,
                        equity_peak TEXT NOT NULL,
                        day_key TEXT NOT NULL,
                        day_start_equity TEXT NOT NULL,
                        updated_ns INTEGER NOT NULL,
                        PRIMARY KEY (account_id, sub_account_id),
                        FOREIGN KEY (account_id) REFERENCES entity_accounts(account_id)
                    );
                    CREATE TABLE IF NOT EXISTS subaccount_strategy_bindings (
                        account_id TEXT NOT NULL,
                        sub_account_id TEXT NOT NULL,
                        binding_revision INTEGER NOT NULL DEFAULT 1,
                        strategy_id TEXT,
                        strategy_version TEXT,
                        strategy_digest TEXT,
                        execution_mode TEXT NOT NULL DEFAULT 'disabled',
                        switch_state TEXT NOT NULL DEFAULT 'steady',
                        pending_strategy_id TEXT,
                        pending_strategy_version TEXT,
                        pending_strategy_digest TEXT,
                        legacy_strategy_ref TEXT,
                        legacy_positions_json TEXT NOT NULL DEFAULT '{}',
                        last_consumed_signal_ns INTEGER NOT NULL DEFAULT 0,
                        last_signal_json TEXT,
                        block_reason TEXT,
                        updated_ns INTEGER NOT NULL,
                        PRIMARY KEY (account_id, sub_account_id),
                        FOREIGN KEY (account_id, sub_account_id)
                            REFERENCES virtual_sub_accounts(account_id, sub_account_id)
                    );
                    CREATE TABLE IF NOT EXISTS entity_broker_snapshots (
                        account_id TEXT PRIMARY KEY,
                        funding_verified INTEGER NOT NULL DEFAULT 0,
                        funding_unverified_reason TEXT,
                        broker_reconciled INTEGER NOT NULL DEFAULT 0,
                        updated_ns INTEGER NOT NULL,
                        FOREIGN KEY (account_id) REFERENCES entity_accounts(account_id)
                    );
                    CREATE TABLE IF NOT EXISTS entity_connection_status (
                        account_id TEXT PRIMARY KEY,
                        venue TEXT NOT NULL DEFAULT 'ibkr_paper',
                        connection_state TEXT NOT NULL DEFAULT 'disconnected',
                        read_only_market_gateway INTEGER NOT NULL DEFAULT 1,
                        preflight_passed INTEGER NOT NULL DEFAULT 0,
                        preflight_digest TEXT,
                        preflight_at_ns INTEGER,
                        last_heartbeat_ns INTEGER,
                        updated_ns INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TABLE IF NOT EXISTS entity_live_grants (
                        account_id TEXT PRIMARY KEY,
                        operator TEXT NOT NULL,
                        parent_profile_digest TEXT NOT NULL,
                        issued_ns INTEGER NOT NULL,
                        armed_ns INTEGER NOT NULL,
                        expires_ns INTEGER NOT NULL,
                        persistent INTEGER NOT NULL DEFAULT 0,
                        account_subject TEXT,
                        revoked INTEGER NOT NULL DEFAULT 0,
                        updated_ns INTEGER NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS stop_new_orders_fences (
                        scope TEXT NOT NULL,
                        account_id TEXT NOT NULL DEFAULT '',
                        sub_account_id TEXT NOT NULL DEFAULT '',
                        active INTEGER NOT NULL DEFAULT 1,
                        reason TEXT,
                        updated_ns INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TABLE IF NOT EXISTS symbol_quarantine_fences (
                        account_id TEXT NOT NULL,
                        instrument_symbol TEXT NOT NULL,
                        active INTEGER NOT NULL DEFAULT 1,
                        reason TEXT NOT NULL DEFAULT '',
                        detected_at_ns INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (account_id, instrument_symbol)
                    );
                    CREATE TABLE IF NOT EXISTS order_reservations (
                        tracking_id TEXT PRIMARY KEY,
                        account_id TEXT NOT NULL,
                        sub_account_id TEXT NOT NULL,
                        status TEXT NOT NULL,
                        updated_ns INTEGER NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS coordinated_parent_orders (
                        parent_tracking_id TEXT PRIMARY KEY,
                        account_id TEXT NOT NULL,
                        environment TEXT NOT NULL,
                        status TEXT NOT NULL,
                        updated_ns INTEGER NOT NULL
                    );
                    """
                )
                # Exercise the exact startup column probes that fail on simplified host tables!
                self._conn.execute(
                    "SELECT account_id, verified_capital, equity_peak, day_key, day_start_equity FROM entity_accounts"
                ).fetchall()
                self._conn.execute(
                    "SELECT account_id, sub_account_id, allocated_capital, available_cash, equity_peak, day_key FROM virtual_sub_accounts"
                ).fetchall()
                if reset_execution_on_startup:
                    self._conn.execute(
                        "UPDATE subaccount_strategy_bindings SET execution_mode = 'signal_only' WHERE execution_mode = 'execution_enabled'"
                    )
                    self._conn.commit()

            def register_entity_account(
                self,
                account_id: str,
                *,
                environment: str,
                currency: str,
                verified_capital: str,
            ) -> None:
                self._conn.execute(
                    """INSERT INTO entity_accounts(
                           account_id, environment, currency, verified_capital,
                           unallocated_cash, execution_enabled, equity_peak,
                           day_key, day_start_equity, reconciliation_clean, updated_ns
                       ) VALUES (?, ?, ?, ?, ?, 0, ?, '2027-01-02', ?, 1, 1000)""",
                    (
                        account_id,
                        environment,
                        currency,
                        verified_capital,
                        verified_capital,
                        verified_capital,
                        verified_capital,
                    ),
                )
                self._conn.commit()

            def register_sub_account(
                self,
                account_id: str,
                sub_account_id: str,
                *,
                allocated_capital: str = "0",
                strategy_id: str | None = None,
                strategy_version: str | None = None,
                strategy_digest: str | None = None,
            ) -> None:
                self._conn.execute(
                    """INSERT INTO virtual_sub_accounts(
                           account_id, sub_account_id, strategy_version_ref,
                           allocated_capital, available_cash, reserved_cash,
                           realized_pnl, gross_realized_pnl, fees_paid,
                           execution_enabled, equity_peak, day_key, day_start_equity, updated_ns
                       ) VALUES (?, ?, ?, ?, ?, '0', '0', '0', '0', 0, ?, '2027-01-02', ?, 1000)""",
                    (
                        account_id,
                        sub_account_id,
                        f"{strategy_id}@v{strategy_version}" if strategy_id else None,
                        allocated_capital,
                        allocated_capital,
                        allocated_capital,
                        allocated_capital,
                    ),
                )
                self._conn.execute(
                    """INSERT INTO subaccount_strategy_bindings(
                           account_id, sub_account_id, binding_revision,
                           strategy_id, strategy_version, strategy_digest,
                           execution_mode, switch_state, updated_ns
                       ) VALUES (?, ?, 1, ?, ?, ?, 'signal_only', 'steady', 1000)""",
                    (
                        account_id,
                        sub_account_id,
                        strategy_id,
                        strategy_version,
                        strategy_digest,
                    ),
                )
                self._conn.commit()

            def close(self) -> None:
                self._conn.close()

        return _IsomorphicFinanceCoordinator, False

    def _seed_source_host_with_finance_coordinator(
        self,
        host_a: _HostHarness,
        store: InMemoryDriveStore,
        setup_conf: str,
        pub_a: str,
    ) -> tuple[str, bool]:
        """Populate Host A using real Finance SubAccountCoordinator (or isomorphic fixture) and export rclone JSON."""
        coord_cls, is_real_finance = self._load_finance_coordinator_cls()
        db_a = host_a.app.strategy.subaccounts.path
        private_dir(db_a.parent)
        coord_a = coord_cls(db_a)
        try:
            coord_a.register_entity_account(
                "ent-paper-recheck3",
                environment="paper",
                currency="USD",
                verified_capital="50000",
            )
            coord_a.register_sub_account(
                "ent-paper-recheck3",
                "sub_alpha",
                allocated_capital="25000",
                strategy_id="strat_spy",
                strategy_version="2.4.0",
                strategy_digest="a" * 64,
            )
        finally:
            coord_a.close()

        host_a.app.strategy.subaccounts.update_risk_policies(
            risk_rules={"max_drawdown_pct": "12.5", "halt_on_slippage_bps": 20},
            risk_limits={"max_notional_usd": "50000", "max_daily_loss_usd": "2000"},
        )
        with store.patch():
            host_a.invoke("drive", profile=setup_conf)
            host_a.invoke("ibkr-channel", channel="paper", value=_synthetic_paper())
            host_a.invoke("databento", value="dbk-recheck3-synthetic")
            host_a.invoke("age-bind", recipient=pub_a)
            exported_rclone = json.dumps(
                export_migration_rclone_json(host_a.app.config)
            )
        return exported_rclone, is_real_finance

    def test_recheck_3_order_a_import_unlock_then_start_finance_coordinator(
        self,
    ) -> None:
        """Recheck #3 Order A: import rclone -> age unlock -> start Finance SubAccountCoordinator (zero no such column: day_key)."""
        import sqlite3

        coord_cls, _is_real = self._load_finance_coordinator_cls()
        host_a = self._new_host("r3-order-a-src")
        host_b = self._new_host("r3-order-a-dst")
        store = InMemoryDriveStore(
            {"config/.keep": b"", "data/history/.keep": b"", "data/universe/.keep": b""}
        )
        setup_conf = _make_rclone_section("setup", "fertile-r3-order-a")
        id_a, pub_a = hm.generate_ephemeral_keypair(prefer_cli=True)

        exported_rclone, _ = self._seed_source_host_with_finance_coordinator(
            host_a, store, setup_conf, pub_a
        )
        with store.patch():
            # Order A step 1: Blank Host B imports rclone JSON BEFORE Finance creates subaccounts.sqlite3
            step1 = host_b.invoke("drive", profile=exported_rclone)
            self.assertEqual(
                step1["migrationProbe"]["plain_restored"]["strategy_bindings_count"], 1
            )
            self.assertEqual(
                step1["migrationProbe"]["plain_restored"]["strategy_bindings_status"],
                "pending_broker_association",
            )
            # Host MUST NOT create simplified subaccounts.sqlite3!
            db_b = host_b.app.strategy.subaccounts.path
            self.assertFalse(db_b.exists())

            # Order A step 2: age unlock & restore
            prev = host_b.invoke("age-unlock-preview", identity=id_a)["preview"]
            done = host_b.invoke(
                "age-unlock-apply",
                ticket=prev["ticket"],
                confirm_overwrite=False,
                confirm_takeover_isolated=True,
            )["unlock"]
            self.assertEqual(done["verification_state"], "decrypt_restore_verified")
            self.assertFalse(db_b.exists())

            # Order A step 3: Start official Finance SubAccountCoordinator -> MUST NOT fail with 'no such column: day_key'!
            coord_b = coord_cls(db_b)
            coord_b.close()
            # Re-open official Finance SubAccountCoordinator to prove persisted schema is intact
            coord_b2 = coord_cls(db_b)
            coord_b2.close()

            # Verify Finance DB has ZERO fabricated verified_capital rows!
            with sqlite3.connect(db_b) as db:
                ent_rows = db.execute(
                    "SELECT account_id, verified_capital, day_key FROM entity_accounts"
                ).fetchall()
                sub_cols = {
                    row[1]
                    for row in db.execute("PRAGMA table_info(virtual_sub_accounts)")
                }
            self.assertEqual(ent_rows, [])
            self.assertTrue({"day_key", "equity_peak", "available_cash"} <= sub_cols)

            # Read back pending bindings & risk policies and run takeover-verify
            b_biz = host_b.app.strategy.subaccounts.export_business_risk_and_bindings()
            self.assertTrue(b_biz["ledger_healthy"])
            self.assertEqual(b_biz["ledger_status"], "ready")
            self.assertEqual(b_biz["risk_rules"]["max_drawdown_pct"], "12.5")
            self.assertEqual(b_biz["risk_limits"]["max_notional_usd"], "50000")
            self.assertEqual(len(b_biz["strategy_bindings"]), 1)
            self.assertEqual(
                b_biz["strategy_bindings"][0]["status"], "pending_broker_association"
            )
            self.assertEqual(b_biz["strategy_bindings"][0]["strategy_id"], "strat_spy")
            self.assertEqual(b_biz["strategy_bindings"][0]["strategy_digest"], "a" * 64)
            self.assertEqual(
                b_biz["strategy_bindings"][0]["execution_mode"], "signal_only"
            )
            self.assertFalse(b_biz["strategy_bindings"][0]["execution_enabled"])

            report = host_b.invoke("takeover-verify")["takeover"]
            rb = report["business_effective"]["risk_and_bindings"]
            self.assertEqual(
                report["business_effective"]["overall"], "partial_pending_verification"
            )
            self.assertTrue(rb["ledger_healthy"])
            self.assertEqual(rb["ledger_status"], "ready")
            self.assertEqual(rb["association_status"], "pending_broker_association")
            self.assertTrue(rb["capital_verification_pending"])
            self.assertTrue(rb["ledger_execution_disabled"])
            self.assertTrue(rb["matches_plain_config"])
            self.assertTrue(
                report["business_effective"]["trading_authorization"][
                    "all_execution_blocked"
                ]
            )
            self.assertFalse(report["live_trading_auto_enabled"])
            self.assertTrue(
                any(
                    "策略绑定待券商建账" in item
                    for item in report["pending_verification"]
                )
            )

    def test_recheck_3_order_b_start_finance_coordinator_then_import_unlock(
        self,
    ) -> None:
        """Recheck #3 Order B: Finance SubAccountCoordinator initializes empty DB -> import rclone -> unlock -> reopen Finance (zero NOT NULL verified_capital crash)."""
        import sqlite3

        coord_cls, _is_real = self._load_finance_coordinator_cls()
        host_a = self._new_host("r3-order-b-src")
        host_b = self._new_host("r3-order-b-dst")
        store = InMemoryDriveStore(
            {"config/.keep": b"", "data/history/.keep": b"", "data/universe/.keep": b""}
        )
        setup_conf = _make_rclone_section("setup", "fertile-r3-order-b")
        id_a, pub_a = hm.generate_ephemeral_keypair(prefer_cli=True)

        exported_rclone, _ = self._seed_source_host_with_finance_coordinator(
            host_a, store, setup_conf, pub_a
        )
        # Order B step 1: Blank Host B initializes official empty Finance ledger FIRST!
        db_b = host_b.app.strategy.subaccounts.path
        private_dir(db_b.parent)
        coord_b = coord_cls(db_b)
        coord_b.close()
        self.assertTrue(db_b.is_file())

        with store.patch():
            # Order B step 2: Import rclone JSON -> MUST NOT crash with IntegrityError NOT NULL verified_capital!
            step1 = host_b.invoke("drive", profile=exported_rclone)
            self.assertEqual(
                step1["migrationProbe"]["plain_restored"]["strategy_bindings_count"], 1
            )
            self.assertEqual(
                step1["migrationProbe"]["plain_restored"]["strategy_bindings_status"],
                "pending_broker_association",
            )

            # Order B step 3: age unlock & restore
            prev = host_b.invoke("age-unlock-preview", identity=id_a)["preview"]
            done = host_b.invoke(
                "age-unlock-apply",
                ticket=prev["ticket"],
                confirm_overwrite=False,
                confirm_takeover_isolated=True,
            )["unlock"]
            self.assertEqual(done["verification_state"], "decrypt_restore_verified")

            # Order B step 4: Re-open official Finance SubAccountCoordinator cleanly!
            coord_b2 = coord_cls(db_b)
            coord_b2.close()

            # Verify ZERO fabricated verified_capital rows in Finance DB!
            with sqlite3.connect(db_b) as db:
                ent_rows = db.execute(
                    "SELECT account_id FROM entity_accounts"
                ).fetchall()
                sub_rows = db.execute(
                    "SELECT account_id, sub_account_id FROM virtual_sub_accounts"
                ).fetchall()
            self.assertEqual(ent_rows, [])
            self.assertEqual(sub_rows, [])

            # Read back restored bindings & risk policies and confirm takeover-verify
            b_biz = host_b.app.strategy.subaccounts.export_business_risk_and_bindings()
            self.assertTrue(b_biz["ledger_healthy"])
            self.assertEqual(b_biz["ledger_status"], "ready")
            self.assertEqual(b_biz["risk_rules"]["max_drawdown_pct"], "12.5")
            self.assertEqual(b_biz["risk_limits"]["max_notional_usd"], "50000")
            self.assertEqual(len(b_biz["strategy_bindings"]), 1)
            self.assertEqual(
                b_biz["strategy_bindings"][0]["status"], "pending_broker_association"
            )
            self.assertEqual(
                b_biz["strategy_bindings"][0]["execution_mode"], "signal_only"
            )
            self.assertFalse(b_biz["strategy_bindings"][0]["execution_enabled"])

            report = host_b.invoke("takeover-verify")["takeover"]
            rb = report["business_effective"]["risk_and_bindings"]
            self.assertEqual(
                report["business_effective"]["overall"], "partial_pending_verification"
            )
            self.assertTrue(rb["ledger_healthy"])
            self.assertEqual(rb["ledger_status"], "ready")
            self.assertEqual(rb["association_status"], "pending_broker_association")
            self.assertTrue(rb["capital_verification_pending"])
            self.assertTrue(rb["ledger_execution_disabled"])
            self.assertTrue(
                report["business_effective"]["trading_authorization"][
                    "all_execution_blocked"
                ]
            )
            self.assertFalse(report["live_trading_auto_enabled"])

    def test_recheck_3_order_c_corrupt_and_incompatible_ledger_protection(
        self,
    ) -> None:
        """Recheck #3 Order C: corrupt or schema-incompatible subaccounts.sqlite3 is explicitly blocked on import and takeover_verify."""
        import sqlite3

        host_a = self._new_host("r3-order-c-src")
        store = InMemoryDriveStore(
            {"config/.keep": b"", "data/history/.keep": b"", "data/universe/.keep": b""}
        )
        setup_conf = _make_rclone_section("setup", "fertile-r3-order-c")
        id_a, pub_a = hm.generate_ephemeral_keypair(prefer_cli=True)
        exported_rclone, _ = self._seed_source_host_with_finance_coordinator(
            host_a, store, setup_conf, pub_a
        )

        with store.patch():
            # Case C1: Corrupt subaccounts.sqlite3 present BEFORE Step 1 import
            host_corrupt = self._new_host("r3-order-c-corrupt")
            db_corrupt = host_corrupt.app.strategy.subaccounts.path
            private_dir(db_corrupt.parent)
            write(db_corrupt, b"corrupted-non-sqlite-payload-bytes")
            with self.assertRaises(Refused) as ctx1:
                host_corrupt.invoke("drive", profile=exported_rclone)
            self.assertEqual(str(ctx1.exception), "business_ledger_unavailable")

            rep_corrupt = host_corrupt.invoke("takeover-verify")["takeover"]
            self.assertEqual(rep_corrupt["business_effective"]["overall"], "not_ready")
            rb1 = rep_corrupt["business_effective"]["risk_and_bindings"]
            self.assertFalse(rb1["ledger_healthy"])
            self.assertEqual(rb1["ledger_status"], "business_ledger_unavailable")
            self.assertEqual(rb1["association_status"], "ledger_unavailable")
            self.assertIn("business_ledger_unavailable", rb1["mismatches"])
            self.assertTrue(
                any(
                    "business_ledger_unavailable" in r
                    for r in rep_corrupt["blocked_reasons"]
                )
            )

            # Case C2: Simplified legacy/broken table missing day_key / equity_peak / available_cash
            host_incompat = self._new_host("r3-order-c-incompat")
            db_incompat = host_incompat.app.strategy.subaccounts.path
            private_dir(db_incompat.parent)
            fd = os.open(db_incompat, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.fchmod(fd, 0o600)
            os.close(fd)
            with sqlite3.connect(db_incompat) as db:
                db.executescript(
                    """
                    CREATE TABLE entity_accounts (account_id TEXT PRIMARY KEY, environment TEXT NOT NULL);
                    CREATE TABLE virtual_sub_accounts (account_id TEXT NOT NULL, sub_account_id TEXT NOT NULL, PRIMARY KEY (account_id, sub_account_id));
                    CREATE TABLE subaccount_strategy_bindings (account_id TEXT NOT NULL, sub_account_id TEXT NOT NULL, PRIMARY KEY (account_id, sub_account_id));
                    """
                )
            with self.assertRaises(Refused) as ctx2:
                host_incompat.invoke("drive", profile=exported_rclone)
            self.assertEqual(str(ctx2.exception), "ledger_schema_incompatible")

            rep_incompat = host_incompat.invoke("takeover-verify")["takeover"]
            self.assertEqual(rep_incompat["business_effective"]["overall"], "not_ready")
            rb2 = rep_incompat["business_effective"]["risk_and_bindings"]
            self.assertFalse(rb2["ledger_healthy"])
            self.assertEqual(rb2["ledger_status"], "ledger_schema_incompatible")
            self.assertIn("ledger_schema_incompatible", rb2["mismatches"])
            self.assertIn("day_key", str(rb2["ledger_error"]))

            # Case C3: Clean import + unlock, then subaccounts.sqlite3 becomes corrupted before takeover_verify
            host_after = self._new_host("r3-order-c-after")
            host_after.invoke("drive", profile=exported_rclone)
            prev = host_after.invoke("age-unlock-preview", identity=id_a)["preview"]
            host_after.invoke(
                "age-unlock-apply",
                ticket=prev["ticket"],
                confirm_overwrite=False,
                confirm_takeover_isolated=True,
            )
            db_after = host_after.app.strategy.subaccounts.path
            private_dir(db_after.parent)
            write(db_after, b"corrupted-after-restore")
            rep_after = host_after.invoke("takeover-verify")["takeover"]
            self.assertEqual(rep_after["business_effective"]["overall"], "not_ready")
            rb3 = rep_after["business_effective"]["risk_and_bindings"]
            self.assertFalse(rb3["ledger_healthy"])
            self.assertEqual(rb3["ledger_status"], "business_ledger_unavailable")
            self.assertIn("business_ledger_unavailable", rb3["mismatches"])
            self.assertTrue(
                any(
                    "business_ledger_unavailable" in r
                    for r in rep_after["blocked_reasons"]
                )
            )

    def test_js_two_step_migration_ui_regression_suite(self) -> None:
        script = REPO / "tests/host_setup_two_step_migration_js_test.mjs"
        proc = subprocess.run(
            ["node", str(script)],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + "\n" + proc.stderr)
        self.assertIn("PASS #313", proc.stdout)


if __name__ == "__main__":
    unittest.main()
