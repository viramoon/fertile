"""Isolated negative and recovery cases complement the real systemd installations."""

from contextlib import ExitStack, closing, contextmanager, nullcontext, redirect_stdout
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO, StringIO
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import admin_access as access
import admin_host as host
import admin_transaction as trx
import fertile_admin as cli
import install_runtime as runtime
import release_control as protocol
import release_identity as identity
import legacy_runtime as legacy

REPO = Path(__file__).resolve().parents[1]
REV = "a" * 40
OLD = "b" * 40
VERSION = "v1.0.0"


class Workspace(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.path = Path(
            self.stack.enter_context(tempfile.TemporaryDirectory())
        ).resolve()

    def replace(self, module, **fields):
        self.stack.enter_context(patch.multiple(module, **fields))


class LegacyWheels(Workspace):
    def setUp(self):
        super().setUp()
        self.old = self.path / "old"
        self.new = self.path / "new"
        for directory in self.old, self.new:
            directory.mkdir()
        self.project = '[project]\nname="fertile-finance"\ndependencies=["nautilus-trader","a==1"]\n'
        self.lock = """
version=1
[[package]]
name="fertile-finance"
version="0"
dependencies=[{name="nautilus-trader"}, {name="a"}]
[package.metadata]
requires-dist=[{name="nautilus-trader"}, {name="a",specifier="==1"}]
[[package]]
name="nautilus-trader"
version="2"
[[package]]
name="a"
version="1"
wheels=[{url="https://example.invalid/a.whl",hash="sha256:SUM"}]
""".replace("SUM", hashlib.sha256(b"old").hexdigest())
        self.write(self.old, self.project, self.lock)
        self.expanded = (
            self.lock.replace('name="a"}]', 'name="a"}, {name="new"}]').replace(
                'specifier="==1"}]', 'specifier="==1"},{name="new",specifier="==2"}]'
            )
            + '[[package]]\nname="new"\nversion="2"\n'
        )
        self.write(
            self.new, self.project.replace('"a==1"', '"a==1","new==2"'), self.expanded
        )

    @staticmethod
    def write(directory, project, lock):
        (directory / "pyproject.toml").write_text(project)
        (directory / "uv.lock").write_text(lock)

    def test_only_additive_application_requirements_can_share_the_wheel(self):
        self.assertEqual(
            legacy.compatible(self.old, self.old), legacy.compatible(self.old, self.new)
        )
        for bad in (
            self.expanded.replace('version="1"', 'version="3"'),
            self.expanded.replace('url="https:', 'url="http:'),
            self.expanded.replace("sha256:", "sha256:f"),
            self.expanded.replace(
                'name="a",specifier="==1"', 'name="a",specifier=">=1"'
            ),
            self.expanded.replace(
                'name="new",specifier="==2"', 'name="new",specifier=">=2"'
            ),
            self.expanded.replace("version=1", "version=2"),
            self.expanded.replace('name="a"\nversion="1"', 'name="dropped"\nversion="1"'),
            self.expanded + '[[package]]\nname="a"\nversion="1"\n',
        ):
            with self.subTest(case=bad), self.assertRaises(ValueError):
                (self.new / "uv.lock").write_text(bad)
                legacy.compatible(self.old, self.new)
        for bad in (
            self.project.replace("a==1", "a>=1"),
            self.project + 'requires-python=">=4"\n',
        ):
            self.write(self.new, bad, self.lock)
            with self.assertRaises(ValueError):
                legacy.compatible(self.old, self.new)

    def test_exact_frozen_runtime_and_guest_filter(self):
        packages, direct = legacy.compatible(self.old, self.new)
        runtime = {"nautilus-trader": "2", "a": "1"}
        self.assertEqual(direct, runtime.keys())
        native = {"wheel": "core.whl", "sha256": hashlib.sha256(b"core").hexdigest()}
        wheelhouse = self.path / "wheelhouse"
        wheelhouse.mkdir()
        rows = []
        for name, version, file, data in (
            ("nautilus-trader", "2", "core.whl", b"core"),
            ("a", "1", "a.whl", b"old"),
            ("new", "2", "new.whl", b"extra"),
        ):
            (wheelhouse / file).write_bytes(data)
            rows.append(
                dict(
                    group="venv",
                    name=name,
                    version=version,
                    file=file,
                    sha256=hashlib.sha256(data).hexdigest(),
                )
            )
        expected = legacy.select(packages, runtime, native, rows)
        self.assertEqual(set(expected), {"core.whl", "a.whl"})
        # Use actual distribution metadata so the CLI must inspect the old venv.
        release = self.path / "release"
        site = release / "runtime/venv/lib/python3.12/site-packages"
        site.mkdir(parents=True)
        (release / "manifest.json").write_text(json.dumps({"nautilus": native}))
        manifest = self.path / "bundle.json"
        manifest.write_text(json.dumps({"wheelhouse": rows}))
        command = [
            sys.executable, "-IB", str(REPO / "tests/legacy_runtime.py"),
            self.old, self.new, release, manifest,
        ]
        failed = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("incomplete frozen legacy runtime", failed.stderr)
        for name, version in runtime.items():
            record = site / f"{name}-{version}.dist-info"
            record.mkdir()
            (record / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n")
        self.assertEqual(json.loads(subprocess.check_output(command)), expected)
        for bad in (
            rows[:1],
            rows + [rows[0]],
            [dict(rows[0], sha256="0" * 64), *rows[1:]],
            [rows[0], dict(rows[1], version="2")],
            [rows[0], dict(rows[1], sha256="0" * 64)],
            [rows[0], dict(rows[1], file="../a.whl")],
        ):
            with self.subTest(case=bad), self.assertRaises(ValueError):
                legacy.select(packages, runtime, native, bad)
        narrow = runpy.run_path(str(REPO / "tests/upgrade-drill.py"))["legacy_wheels"]
        with self.assertRaises(ValueError):
            narrow(wheelhouse, {**expected, "absent.whl": "0" * 64}, native)
        with self.assertRaises(ValueError):
            narrow(wheelhouse, {"a.whl": expected["a.whl"]}, native)
        with self.assertRaises(ValueError):
            narrow(
                wheelhouse,
                dict.fromkeys(expected, "0" * 64) | {"core.whl": native["sha256"]},
                native,
            )
        self.assertTrue((wheelhouse / "new.whl").exists())
        narrow(wheelhouse, expected, native)
        self.assertEqual({p.name for p in wheelhouse.iterdir()}, set(expected))


class ProductionAccess(Workspace):
    def setUp(self):
        super().setUp()
        self.replace(host, ROOT=self.path)
        self.replace(access, SITE=self.path / "Caddyfile", UNIT=self.path / "service")
        self.config = self.path / "config/runtime.env"
        self.config.parent.mkdir(mode=0o750)
        self.config.write_text("# retained\nWEB_PORT=9182\n")
        self.config.chmod(0o600)
        self.replace(runtime, CONFIG=self.config)

    def choose(self, *options, installed=False):
        args = cli.parser().parse_args(["install", "production", *options])
        return access.select(args, installed)

    def test_fresh_caddy_and_repeat_without_reinstall(self):
        binary = self.path / "caddy"
        self.replace(access, BINARY=binary)

        def atomic(path, data):
            path.write_bytes(data)

        with (
            patch.object(host, "atomic", atomic),
            patch.object(
                host, "install_dependencies", side_effect=lambda _: binary.touch()
            ) as install,
            patch.object(trx, "systemctl") as system,
            patch.object(subprocess, "run") as run,
        ):
            access.prepare()
            system.assert_any_call("mask", "caddy.service")
            self.assertEqual(access.UNIT.read_bytes(), access.SERVICE)
            self.assertIn(b"StateDirectory=fertile-https", access.SERVICE)
            access.publish(access.site("dash.example.org", 9182))
            self.assertEqual(run.call_args.args[0][1], "validate")
            system.assert_any_call("enable", access.UNIT.name)
            system.assert_any_call("restart", access.UNIT.name)
            access.prepare()
            install.assert_called_once_with(["caddy"])
            access.publish(None)
            system.assert_any_call("disable","--now",access.UNIT.name)
            self.assertFalse(access.SITE.exists())

    def test_first_prompt_and_unattended(self):
        with (
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(sys.stdout, "isatty", return_value=True),
            patch(
                "builtins.input",
                side_effect=[
                    "",
                    "2",
                    "Dash.Example.org",
                    "3",
                    "https://203.0.113.1:443/",
                ],
            ) as ask,
        ):
            self.assertEqual(self.choose("--dry-run"), ("", False))
            self.assertIsNone(self.choose(installed=True))
            self.assertEqual(self.choose("--local-only"), ("", False))
            self.assertEqual(
                self.choose("--domain", "Example.org"), ("https://example.org", True)
            )
            ask.assert_not_called()
            self.assertEqual(self.choose(), ("", False))
            self.assertEqual(self.choose(), ("https://dash.example.org", True))
            self.assertEqual(self.choose(), ("https://203.0.113.1", False))
        with patch.object(sys.stdin, "isatty", return_value=False):
            self.assertEqual(self.choose(), ("", False))
        with self.assertRaises(SystemExit):
            self.choose("--domain", "example.org", "--local-only")
        with self.assertRaises(ValueError):
            access.select(
                cli.parser().parse_args(["install", "research", "--local-only"]), False
            )

    def test_invalid_origin_and_conflicts(self):
        self.assertEqual(
            access.origin("https://[2001:db8::1]:8443/"), "https://[2001:db8::1]:8443"
        )
        for value in (
            "http://a.org",
            "https://a.org?x",
            "https://key@a.org",
            "https://a.org/path",
            "https://a.org:0",
            "https://a.org#x",
            "https://a.org\n",
        ):
            with self.assertRaises(ValueError):
                access.origin(value)
        for name in (
            "*.example.org",
            "a.org\nimport x",
            "127.0.0.1",
            "https://a.org",
            "a.org:443",
        ):
            with self.assertRaises(ValueError):
                access.domain_name(name)
        with (
            patch.object(
                socket, "getaddrinfo", return_value=[(0, 0, 0, "", ("127.0.0.1", 443))]
            ),
            self.assertRaises(ValueError),
        ):
            access.precheck("a.org", False)
        with (
            patch.object(
                socket, "getaddrinfo", return_value=[(0, 0, 0, "", ("1.1.1.1", 443))]
            ),
            patch.object(socket, "socket") as sock,
        ):
            sock.return_value.__enter__.return_value.bind.side_effect = OSError("busy")
            with self.assertRaisesRegex(ValueError, "80"):
                access.precheck("a.org", False)
        access.UNIT.write_bytes(b"other site")
        with self.assertRaises(ValueError):
            access.preview(("", False))
        self.assertEqual(access.UNIT.read_bytes(), b"other site")

    def test_caddy_install_interrupted_by_lock_retries_in_place(self):
        binary = self.path / "caddy"
        self.replace(access, BINARY=binary)
        attempts = []

        def install(packages):
            attempts.append(packages)
            if len(attempts) == 1:
                raise host.AptLockTimeout("lock busy")
            binary.touch()

        def atomic(path, data):
            path.write_bytes(data)

        with (
            patch.object(host, "atomic", atomic),
            patch.object(host, "install_dependencies", side_effect=install),
            patch.object(trx, "systemctl") as system,
            patch.object(access, "precheck") as precheck,
            patch.object(shutil, "which", return_value=None),
        ):
            with self.assertRaises(host.AptLockTimeout):
                access.prepare()
            # Ownership is recorded before the mask, so the retry recognises
            # its own unit instead of reporting a foreign Caddy.
            self.assertEqual(access.UNIT.read_bytes(), access.SERVICE)
            self.assertEqual(
                system.call_args_list[0].args, ("mask", "caddy.service")
            )
            self.assertEqual(access.preview(("https://dash.example.org", True)), 9182)
            precheck.assert_called_once_with("dash.example.org", False)
            access.prepare()
            self.assertEqual(attempts, [["caddy"], ["caddy"]])
            self.assertEqual(
                [c.args for c in system.call_args_list].count(("mask", "caddy.service")), 2
            )
            access.prepare()
            self.assertEqual(len(attempts), 2)

    def test_failed_entry_reports_local_and_public_status(self):
        secrets = self.path / "secrets"
        secrets.mkdir()
        (secrets / "production.enabled").touch()
        cases = [
            (("https://dash.example.org", True), "sudo fertile access --domain dash.example.org"),
            (
                ("https://gw.example.org:8443", False),
                "sudo fertile access --public-origin https://gw.example.org:8443",
            ),
        ]
        for entry, command in cases:
            with (
                self.subTest(entry=entry),
                patch.object(access, "wait_browser") as probe,
                patch.object(access, "preview", return_value=9182),
                patch.object(
                    access, "configure", side_effect=host.AptLockTimeout("软件包锁被占用")
                ),
                patch.object(host, "plain_terminal", return_value=False),
            ):
                with self.assertRaises(access.AccessPending) as caught:
                    access.apply(entry)
                message = str(caught.exception)
                self.assertIn("本机服务：已就绪，http://127.0.0.1:9182", message)
                self.assertIn(f"公网入口：{entry[0]} 未就绪，软件包锁被占用", message)
                self.assertIn(f"原地执行 {command}", message)
                self.assertIn("无需重装或重置管理密钥", message)
                self.assertEqual(probe.call_count, 2)
        self.assertEqual(access.retry_command(("", False)), "sudo fertile access --local-only")
        with (
            patch.object(access, "wait_browser"),
            patch.object(access, "preview", return_value=9182),
            patch.object(access, "configure", side_effect=host.AptLockTimeout("lock busy")),
            patch.object(host, "plain_terminal", return_value=True),
            self.assertRaises(access.AccessPending) as caught,
        ):
            access.apply(cases[0][0])
        self.assertTrue(str(caught.exception).isascii())
        self.assertIn("sudo fertile access --domain dash.example.org", str(caught.exception))
        self.assertTrue(issubclass(access.AccessPending, RuntimeError))
        self.assertIn("except access.AccessPending", (REPO / "scripts/fertile_admin.py").read_text())

    def test_switch_repeat_and_restore(self):
        first = ("https://a.example.org", True)
        original = self.config.read_bytes()

        def helper(action, value):
            self.assertEqual(action, "origin")
            runtime.set_origin(value)

        def publish(data):
            if data is None:
                access.SITE.unlink()
            else:
                access.SITE.write_bytes(data)

        with (
            patch.object(access, "prepare"),
            patch.object(host, "helper", helper),
            patch.object(access, "publish", side_effect=publish) as write,
            patch.object(trx, "systemctl") as system,
            patch.object(access, "wait_browser") as probe,
        ):
            access.configure(first, 9182)
            access.configure(first, 9182)
            write.assert_called_once_with(access.site("a.example.org", 9182))
            self.assertIn(b"127.0.0.1:9182", access.SITE.read_bytes())
            self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
            probe.side_effect = [None, ssl.SSLCertVerificationError("wrong name")]
            with self.assertRaises(ssl.SSLCertVerificationError):
                access.configure(("https://b.example.org", False), 9182)
            self.assertEqual(
                access.SITE.read_bytes(), access.site("a.example.org", 9182)
            )
            self.assertEqual(
                runtime.read_settings(self.config)["WEB_PUBLIC_ORIGIN"], first[0]
            )
            probe.side_effect = None
            access.configure(("", False), 9182)
            self.assertFalse(access.SITE.exists())
            self.assertEqual(self.config.read_bytes(), original)
            for call in system.call_args_list:
                self.assertIn(call.args[-1], ("fertile-web.service", access.UNIT.name))

    def test_gateway_tls_dns_ip_and_mismatch(self):
        cert, key = self.path / "cert", self.path / "key"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ed25519",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=dash.example.org",
                "-addext",
                "subjectAltName=DNS:dash.example.org,IP:127.0.0.1",
                "-keyout",
                key,
                "-out",
                cert,
            ],
            check=True,
            capture_output=True,
        )
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                requests.append(
                    (self.headers.get("Origin"), self.headers.get("Authorization"))
                )
                self.send_response(401 if self.path == "/manage/production/" else 200)
                self.end_headers()
                self.wfile.write(b'{"subject":"anonymous","products":[]}')

        server = self.stack.enter_context(
            ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.stack.callback(server.shutdown)
        port = server.server_port
        local = socket.getaddrinfo("127.0.0.1", port, type=socket.SOCK_STREAM)
        with (
            patch.dict(os.environ, SSL_CERT_FILE=str(cert)),
            patch.object(socket, "getaddrinfo", return_value=local),
        ):
            for name in ("dash.example.org", "127.0.0.1"):
                value = f"https://{name}:{port}"
                access.check_browser(value, 9182)
                self.assertEqual(requests[-3:], [(value, None)] * 3)
            with self.assertRaises(ssl.SSLCertVerificationError):
                access.check_browser(f"https://wrong.example.org:{port}", 9182)


class Provenance(Workspace):
    def test_real_tls_transfer_interruption_and_checksum_failure_keep_previous_file(
        self,
    ):
        cert = self.path / "server-cert"
        key = self.path / "ephemeral-key"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ed25519",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                key,
                "-out",
                cert,
            ],
            check=True,
            capture_output=True,
        )
        target = self.path / "package"
        target.write_bytes(b"previous")
        complete = b"synthetic archive body"
        before = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                before.append(target.read_bytes())
                self.send_response(200)
                self.send_header("Content-Length", str(len(complete)))
                self.end_headers()
                self.wfile.write(complete[:4] if len(before) == 1 else complete)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        url = f"https://127.0.0.1:{server.server_port}/archive"
        expected = hashlib.sha256(complete).hexdigest()
        with self.assertRaisesRegex(ValueError, "GitHub"):
            protocol.fetch(url, target, expected)
        with patch.dict(
            os.environ,
            CURL_CA_BUNDLE=str(cert),
            NO_PROXY="127.0.0.1",
            no_proxy="127.0.0.1",
        ):
            protocol._download_https(url, target, expected)
            self.assertEqual(before, [b"previous", b"previous"])
            self.assertEqual(target.read_bytes(), complete)
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                protocol._download_https(url, target, "0" * 64)
            self.assertEqual(target.read_bytes(), complete)

    def test_standalone_installer_recovers_only_reviewed_controller(self):
        source = self.path / "install.sh"
        source.write_bytes(protocol.installer(REPO))
        folder = self.path / "controller"
        protocol.write_control(source, folder)
        self.assertEqual(protocol.controller_id(folder), protocol.controller_id(REPO))
        self.assertEqual(
            {str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file()},
            set(protocol.CONTROL),
        )
        result = subprocess.run(
            ["bash", source, "--help"], capture_output=True, text=True, check=True
        )
        self.assertIn("--from-source", result.stdout)
        self.assertFalse((self.path / "state").exists())
        (folder / "scripts/runtime_root.py").write_text("changed")
        self.assertNotEqual(
            protocol.controller_id(folder), protocol.controller_id(REPO)
        )

    def test_inconsistent_or_unsigned_checksums_rejected(self):
        checks = self.path / "SHA256SUMS"
        entries = "".join(
            "a" * 64 + "  " + n + "\n"
            for n in (
                "install.sh",
                "manifest.json",
                "RELEASE-NOTES.md",
            )
        )
        for extra in ("../outside", "/tmp/file", "install.sh", "file name", "-o"):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                checks.write_text(entries + "b" * 64 + "  " + extra + "\n")
                protocol.checksums(checks)
        checks.write_text(entries)
        key = self.path / "test.pem"
        public = self.path / "public.pem"
        subprocess.run(
            ["openssl", "genpkey", "-algorithm", "ED25519", "-out", key], check=True
        )
        subprocess.run(
            ["openssl", "pkey", "-in", key, "-pubout", "-out", public], check=True
        )
        subprocess.run(
            [
                "openssl",
                "pkeyutl",
                "-sign",
                "-rawin",
                "-in",
                checks,
                "-inkey",
                key,
                "-out",
                self.path / "SHA256SUMS.sig",
            ],
            check=True,
        )
        public.chmod(0o644)
        if os.getuid() == 0:
            # A root installer must also reject a replaceable /tmp ancestor.
            with self.assertRaisesRegex(ValueError, "protected"):
                protocol.authenticate(self.path, VERSION, public)
        else:
            self.assertEqual(len(protocol.authenticate(self.path, VERSION, public)), 3)
            checks.write_text(entries.replace("aa", "bb"))
            with self.assertRaises(subprocess.CalledProcessError):
                protocol.authenticate(self.path, VERSION, public)
        public.chmod(0o666)
        with self.assertRaisesRegex(ValueError, "protected"):
            protocol.authenticate(self.path, VERSION, public)

    def test_signature_verifier_preserves_only_https_routing(self):
        route = {"HTTPS_PROXY": "http://proxy.invalid", "no_proxy": "localhost"}
        untrusted = {
            "PATH": "/arbitrary",
            "HOME": "/untrusted",
            "SSL_CERT_FILE": "test-only",
            "COSIGN_REPOSITORY": "foreign",
            "TUF_ROOT": "external",
            "OTHER": "for-child-only",
        }
        with patch.dict(os.environ, {**route, **untrusted}, clear=True):
            self.assertEqual(
                protocol.verifier_env(self.path),
                {"HOME": str(self.path), "PATH": os.defpath, **route},
            )

    def test_no_unsigned_version_or_ambiguous_source(self):
        for args in (
            ["--commit", REV],
            ["--from-source"],
            ["--version", "main"],
            ["--from-source", "--version", VERSION, "--commit", REV],
            ["--candidate-dir", str(self.path), "--version", VERSION, "--commit", REV],
            ["--from-source", "--commit", "b" * 7],
            ["--version", "v01.0.1"],
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                cli.identifier(cli.parser().parse_args(["install", *args]))
        for ref, option in ((REV, "--commit"), (VERSION, "--version")):
            args = cli.parser().parse_args(["install", "--from-source", option, ref])
            self.assertEqual(cli.identifier(args), ref)

    def test_online_preflight_requires_published_assets_and_available_sources(self):
        args = cli.parser().parse_args(["install", "--version", "v2.0.0", "--dry-run"])
        assets = [
            {"name": name, "state": "uploaded", "size": 1024}
            for name in (
                protocol.archive_name(args.version),
                "manifest.json",
                "install.sh",
                "SHA256SUMS",
                "SHA256SUMS.sigstore.json",
                "RELEASE-NOTES.md",
                "nautilus-source.tar.zst",
            )
        ]
        record = {"tag_name": args.version, "draft": False, "prerelease": False, "assets": assets}
        with patch.object(cli, "github", return_value=record) as api:
            cli.check_remote(args, args.version)
            api.assert_called_once_with("releases/tags/v2.0.0")
            for key, value in (("draft", True), ("prerelease", True), ("tag_name", VERSION)):
                api.return_value = {**record, key: value}
                with self.assertRaises(ValueError):
                    cli.check_remote(args, args.version)
            api.return_value = record
            for key, value in (("state", "processing"), ("size", 0), ("size", protocol.MAX_BYTES)):
                with patch.dict(assets[0], {key: value}), self.assertRaises(ValueError):
                    cli.check_remote(args, args.version)
            api.return_value = None
            self.assertIsNone(cli.latest())
            args = cli.parser().parse_args(["install", "--from-source", "--commit", REV, "--dry-run"])
            with self.assertRaises(ValueError):
                cli.check_remote(args, REV)
            api.return_value = {"type": "file", "path": "scripts/release_identity.py", "size": 1}
            cli.check_remote(args, REV)
            api.assert_called_with("contents/scripts/release_identity.py?ref=" + REV)

    def test_missing_signature_or_release_never_switches_install_source(self):
        with patch.object(cli, "github", return_value=None) as request:
            for options in ([], ["--version", VERSION]):
                args = cli.parser().parse_args(["install", *options])
                with self.assertRaisesRegex(ValueError, "--from-source --commit") as problem:
                    cli.identifier(args)
                self.assertIn("--trust-key", str(problem.exception))
                self.assertFalse(args.from_source)
            request.assert_called_once_with("releases/latest")
            request.reset_mock()
            local = cli.parser().parse_args(["install", "--dry-run"])
            self.assertIn("仅检查本机", cli.identifier(local))
            request.assert_not_called()
            request.return_value = dict(
                tag_name="v2.0.0", draft=False, prerelease=False,
                assets=[dict(name="SHA256SUMS", state="uploaded", size=12)],
            )
            args = cli.parser().parse_args(["install"])
            selected = cli.identifier(args)
            self.assertEqual(selected, "v2.0.0")
            with (
                patch.object(host, "check_os", return_value=("ubuntu", "24.04")),
                patch.object(host, "resources"), patch.object(host, "free_ports"),
                patch.object(host, "packages", return_value=[]),
                patch.object(host, "public_config", return_value={}),
                patch.object(trx, "current", return_value=None),
                self.assertRaisesRegex(ValueError, "正式制品缺失.*--from-source --commit"),
            ):
                cli.preflight(args, selected)
            request.assert_called_with("releases/tags/v2.0.0")
            self.assertFalse(args.from_source)

    def test_verified_bundle_binds_candidate_and_profile(self):
        archive = protocol.archive_name(VERSION)
        for filename in (archive, "install.sh"):
            (self.path / filename).write_bytes(b"candidate")
        wheel = {"sha256": "f" * 64, "manifest_sha256": "e" * 64}
        modes = {"ci-pr": {"sha256": "d" * 64}, "release": wheel}
        accepted = {
            "modes": modes,
            "exact_match": True,
            "golden_match": True,
            "finance": OLD,
            "fertile": REV,
        }
        build = {
            "fertile": REV,
            "fertile_commit": REV,
            "finance_commit": OLD,
            "fertile_version": VERSION[1:],
            "format": 2,
            "high_precision": True,
            "build_mode": "release",
            "target_os": "Linux",
            "target_arch": "x86_64",
            "nautilus": wheel,
        }

        def verify(changes, report, commit=REV):
            changed = build | changes
            manifest = {
                "schema": 1,
                "asset": archive,
                "sha256": identity.digest(self.path / archive),
                "release": changed | {"release_id": identity.fingerprint(changed)},
                "acceptance": accepted | report,
            }
            (self.path / "manifest.json").write_text(json.dumps(manifest))
            sums = {p.name: identity.digest(p) for p in self.path.iterdir()}
            return protocol.verify_release(self.path, sums, VERSION, commit)

        self.assertEqual(verify({}, {})["asset"], archive)
        for change in (
            {"build_mode": "ci-pr"},
            {"high_precision": False},
            {"format": 1},
            {"target_arch": "arm64"},
            {"fertile_commit": OLD},
            {"nautilus": wheel | {"sha256": "c" * 64}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                verify(change, {})
        for evidence in (
            {"golden_match": False},
            {"exact_match": False},
            {"finance": REV},
            {"modes": {"release": wheel, "ci-pr": wheel}},
        ):
            with self.subTest(evidence=evidence), self.assertRaises(ValueError):
                verify({}, evidence)
        with self.assertRaises(ValueError):
            verify({}, {}, OLD)

    def test_no_unsafe_payload(self):
        for path in (
            "../x",
            "/x",
            "release/../cfg",
            "release//bin/web",
            "release/x.db",
            "release/.git/refs",
            "release/.ssh/known_hosts",
            "release/x.pem",
            "release/secrets/a",
            "release/data.csv",
            "release/data.parquet",
            "platform/test.pyc",
            "cache/x",
            "release/key.env",
            "release/b\nc",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                protocol.safe_member(path)

    @unittest.skipUnless(shutil.which("zstd"), "zstd required to exercise the stream")
    def test_stream_checks_type_mode_digest_duplicates_and_missing_files(self):
        name = "release/bin/web"
        attrs = {"mode": 0o755, "size": 1, "sha256": hashlib.sha256(b"x").hexdigest()}
        for index, case in enumerate(
            ("ok", "link", "mode", "digest", "duplicate", "missing")
        ):
            with self.subTest(case=case):
                raw = BytesIO()
                with tarfile.open(fileobj=raw, mode="w") as archive:
                    member = tarfile.TarInfo(name)
                    member.mode = 0o644 if case == "mode" else 0o755
                    member.size = 1
                    if case == "link":
                        member.type = tarfile.SYMTYPE
                        member.linkname = "/etc/passwd"
                        member.size = 0
                    if case != "missing":
                        archive.addfile(
                            member, BytesIO(b"a" if case == "digest" else b"x")
                        )
                    if case == "duplicate":
                        archive.addfile(member, BytesIO(b"x"))
                with tempfile.TemporaryFile() as stream:
                    subprocess.run(
                        ["zstd", "-q", "-c"],
                        input=raw.getvalue(),
                        stdout=stream,
                        check=True,
                    )
                    stream.seek(0)
                    out = self.path / str(index)
                    if case == "ok":
                        protocol.unpack(stream, out, {name: attrs})
                        self.assertEqual((out / name).read_bytes(), b"x")
                        self.assertEqual((out / name).stat().st_mode & 0o777, 0o750)
                    else:
                        with self.assertRaises(ValueError):
                            protocol.unpack(stream, out, {name: attrs})

    def test_service_paths_are_checked_across_read_boundaries(self):
        import verify_candidate

        valid = b"cargo/registry/src/example/src/lib.rs"
        self.assertEqual(
            verify_candidate.inspect_stream(BytesIO(valid), "web", service=True),
            hashlib.sha256(valid).hexdigest(),
        )
        for leak in (
            b"/tools/cargo/registry/src/example",
            b"/.cargo/registry/src/example",
            b"/cache/build/.work-abcd/web",
        ):
            with (
                self.subTest(leak=leak),
                self.assertRaisesRegex(ValueError, "build path"),
            ):
                prefix = b"x" * (1024**2 - 10) + b"/build"
                verify_candidate.inspect_stream(
                    BytesIO(prefix + leak), "finance-api", service=True
                )

    def test_source_and_runtime_cache_reject_profile_downgrade(self):
        for bad in (
            {"BUILD_MODE": "ci-pr", "FERTILE_PROFILE": "stable"},
            {"BUILD_MODE": "unknown"},
            {"BUILD_MODE": ""},
            {"HIGH_PRECISION": "false"},
            {"CARGO_PROFILE_RELEASE_OPT_LEVEL": "0"},
            {"CARGO_ENCODED_RUSTFLAGS": "--remap-path-prefix=/=other"},
            {"RUSTFLAGS": "-Copt-level=0"},
        ):
            with self.subTest(bad=bad):
                result = subprocess.run(
                    ["bash", "scripts/build-release.sh"],
                    cwd=REPO,
                    env={**os.environ, "FERTILE_ROOT": str(self.path), **bad},
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 2)
                self.assertFalse((self.path / "current").exists())
        site = self.path / "lib/python3.12/site-packages"
        site.mkdir(parents=True)
        (site / "library.so").write_bytes(b"native")
        seal = identity.runtime_digest(self.path)
        record = site / "package.dist-info"
        record.mkdir()
        (record / "direct_url.json").write_text("{}")
        self.assertEqual(identity.runtime_digest(self.path), seal)
        (site / "library.so").write_bytes(b"different")
        self.assertNotEqual(identity.runtime_digest(self.path), seal)
        (site / "foreign").symlink_to("/tmp")
        with self.assertRaises(ValueError):
            identity.runtime_digest(self.path)


class PlatformAndState(Workspace):
    def setUp(self):
        super().setUp()
        self.replace(
            runtime,
            ROOT=self.path,
            CONFIG=self.path / "config/runtime.env",
            RELEASES=self.path / "releases",
            PLATFORM=self.path / "tools/production",
            ACTIVE=self.path / "current",
        )
        self.replace(host, ROOT=self.path)
        runtime.init()

    def test_production_probe_uses_rotated_local_identity_and_never_follows_redirects(self):
        seen = []
        secret = self.path / "secrets/web.env"

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization")))
                if len(seen) == 2:
                    self.send_response(302)
                    self.send_header("Location", "/unexpected")
                else:
                    self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                tokens = [os.urandom(20).hex() for _ in range(2)]
                for i, token in enumerate(tokens):
                    secret.write_text("WEB_ADMIN_TOKEN=" + token + "\n")
                    secret.chmod(0o600)
                    if not i:
                        self.assertEqual(runtime.managed_web_status(server.server_port), {"ok": True})
                    else:
                        with self.assertRaisesRegex(ValueError, "status unavailable"):
                            runtime.managed_web_status(server.server_port)
                secret.chmod(0o644)
                with self.assertRaises(ValueError):
                    runtime.managed_web_status(server.server_port)
                self.assertEqual(
                    seen, [("/api/v1/system/status", "Bearer " + t) for t in tokens]
                )
            finally:
                server.shutdown()
                worker.join(timeout=3)

    def test_supported_arch_and_resources(self):
        for pair in protocol.SUPPORTED:
            self.assertEqual(
                host.check_os({"ID": pair[0], "VERSION_ID": pair[1]}, "x86_64"), pair
            )
        for name, version, arch in (
            ("debian", "13", "x86_64"),
            ("ubuntu", "24.04", "aarch64"),
            ("ubuntu", "22.04", "x86_64"),
            ("fedora", "42", "x86_64"),
        ):
            with self.assertRaises(ValueError):
                host.check_os({"ID": name, "VERSION_ID": version}, arch)
        with (
            patch.object(host.os, "cpu_count", return_value=4),
            patch.object(host.os, "sysconf", side_effect=[4_000_000, 4096]),
            patch.object(host.shutil, "disk_usage") as space,
        ):
            space.return_value.free = 1024
            with self.assertRaisesRegex(ValueError, "磁盘不足"):
                host.resources(self.path, False)

    def test_setup_packages_and_only_explicit_read_only_gateway(self):
        for distro, version, suffix in (("ubuntu", "24.04", "t64"), ("debian", "12", "")):
            with (
                self.subTest(distro=distro),
                patch.object(host, "check_os", return_value=(distro, version)),
                patch.object(host, "missing_packages", side_effect=list),
            ):
                base = host.packages(False)
                build = host.packages(True)
                self.assertNotIn("git", base)
                self.assertNotIn("rclone", base)
                self.assertIn("libssl3" + suffix, base)
                self.assertIn("git", build)
                self.assertEqual(host.setup_packages(), ["rclone", "python3-cryptography"])
                gateway = host.setup_packages(True)
                for name in ("libgtk-3-0" + suffix, "libasound2" + suffix, "xvfb", "xauth"):
                    self.assertIn(name, build)
                    self.assertIn(name, gateway)
        with (
            patch.object(sys, "argv", ["fertile", "install", "--with-gateway"]),
            patch.object(cli.os, "umask"),
            patch.object(cli, "operation") as operation,
            self.assertRaisesRegex(ValueError, "仅与 --setup"),
        ):
            cli.main()
        operation.assert_not_called()

    def test_clean_inbox_and_existing_or_custom_catalog(self):
        research = self.path / "data/research"
        inbox = research / "research-v2"
        for path in (research, inbox):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        (inbox / "retained").write_text("pending")
        research.chmod(0o500)
        runtime.init()
        self.assertEqual((inbox / "retained").read_text(), "pending")
        self.assertEqual(research.stat().st_mode & 0o777, 0o500)
        research.chmod(0o700)
        research.rename(self.path / "saved")
        runtime.CONFIG.write_text(runtime.ENV + f"FERTILE_RESEARCH_ROOT={self.path}/saved\n")
        runtime.init()
        self.assertFalse(research.exists())

    def test_unset_strategy_sync_needs_an_unbound_offline_host_for_maintenance(self):
        base = "FERTILE_PROFILE=stable\nFERTILE_MARKET_SOURCE=replay\n"
        runtime.CONFIG.write_text(base)
        runtime.init()
        self.assertNotIn("FERTILE_ENABLE_STRATEGY_SYNC", runtime.settings())
        for name in ("secrets/paper-strategies.conf", "data/replay/private-strategies/.destination"):
            target = self.path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.touch(mode=0o600)
            with self.assertRaisesRegex(ValueError, "disable optional strategy sync"):
                runtime.settings()
            target.unlink()
        for sync in ("", "0", "1"):
            for publish in ("", "0", "1"):
                expected = base + f"FERTILE_ENABLE_STRATEGY_SYNC={sync}\nFERTILE_ENABLE_STRATEGY_PUBLISH={publish}\n"
                runtime.CONFIG.write_text(expected)
                runtime.init()
                self.assertEqual(runtime.CONFIG.read_text(), expected)
                if sync == publish == "0":
                    self.assertEqual(runtime.settings()["FERTILE_ENABLE_STRATEGY_SYNC"], "0")
                else:
                    with self.assertRaisesRegex(ValueError, "strategy sync and publication"):
                        runtime.settings()

    def test_local_ports_and_symlinks(self):
        self.assertEqual(host.ports({}), [8090, 8081, 8082])
        for port in (0, 1, 8080, 8081, 8082, 99999):
            with self.assertRaises(ValueError):
                host.ports({"WEB_PORT": port})
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            with self.assertRaisesRegex(ValueError, "释放端口"):
                host.free_ports([sock.getsockname()[1]])
        lock = self.path / "run/control.lock"
        lock.unlink()
        lock.symlink_to(runtime.CONFIG)
        with self.assertRaises(OSError):
            runtime.init()
        self.assertEqual(runtime.CONFIG.read_text(), runtime.ENV)
        with self.assertRaises(ValueError):
            host.safe_root(self.path / "run/control.lock")

    def test_no_config_overwrite_or_automatic_trading(self):
        settings = runtime.CONFIG
        private = self.path / "secrets/opaque"
        private.write_text("synthetic")
        for risk in (
            "FERTILE_MARKET_SOURCE=ib",
            "FERTILE_DATA_ROOT=/other",
            "FERTILE_ENABLE_ACCOUNTS=1",
            "FERTILE_PROFILE=cloudbox",
            "FERTILE_ENABLE_OPTION_HISTORY=1",
            "FERTILE_ENABLE_FINANCE_HYPERLIQUID=1",
            "FERTILE_ENABLE_FINANCE_PROJECTOR=1",
            "FINANCE_COLLECTOR_CONFIG=/custom/config.yaml",
            "FERTILE_RESEARCH_ROOT=/external",
        ):
            expected = runtime.ENV + risk + "\n"
            settings.write_text(expected)
            runtime.init()
            self.assertEqual(settings.read_text(), expected)
            with self.assertRaises(ValueError):
                runtime.settings()
        self.assertEqual(private.read_text(), "synthetic")
        settings.write_text(runtime.ENV)
        self.assertEqual(runtime.settings()["FERTILE_MARKET_SOURCE"], "replay")

    def test_real_sqlite_drain_and_checked_restore(self):
        base = self.path / "data/replay/finance-state/backtests"
        base.mkdir(parents=True)
        with closing(sqlite3.connect(base / "jobs.sqlite3")) as db, db:
            db.executescript(
                "CREATE TABLE jobs(status TEXT); CREATE TABLE job_leases(id INT);"
                "INSERT INTO jobs VALUES ('running');"
            )
            self.assertFalse(runtime.quiescent())
            db.executescript(
                "UPDATE jobs SET status='succeeded'; INSERT INTO job_leases VALUES(1);"
            )
            self.assertFalse(runtime.quiescent())
            db.executescript("DELETE FROM job_leases;")
        self.assertTrue(runtime.quiescent())
        file = self.path / "data/business"
        file.write_bytes(b"historical")
        tx = "d" * 32
        with patch.object(runtime.os, "sync"), redirect_stdout(StringIO()) as out:
            runtime.backup(tx)
            expected = out.getvalue().strip()
            file.write_bytes(b"new incompatible history")
            runtime.restore(tx, expected)
            runtime.restore(tx, expected)
        self.assertEqual(file.read_bytes(), b"historical")
        self.assertEqual(
            (runtime.snapshot(tx) / "failed-data/business").read_bytes(),
            b"new incompatible history",
        )
        (runtime.snapshot(tx) / "data/business").write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "backup changed"):
            runtime.restore(tx, expected)

    def test_v1_rollback_checks_key_names_before_stopping_and_replacing_current(self):
        legacy = trx.LEGACY
        for sha in (REV, legacy):
            sql = trx.release(sha) / "finance/sql/backtest-queue.sql"
            sql.parent.mkdir(parents=True)
            sql.write_text("identical")
        runtime.switch(REV)
        args = cli.parser().parse_args(["rollback", "--commit", legacy, "--dry-run"])
        self.replace(
            host,
            check_os=lambda *_: ("debian", "12"),
            resources=lambda *args, **kwargs: None,
            packages=lambda *_: [],
            helper=lambda *args, **kwargs: "0",
        )
        self.replace(
            trx,
            verify=lambda *_: None,
            adopt=lambda *_: None,
            owned=lambda *_: None,
            check_running=lambda *_: None,
            read=lambda *_: {"manifest": {"toolchain": {"postgres": "17.12"}}},
            ledger=lambda: [],
            validate_schema=lambda *args, **kwargs: False,
        )
        cases = [
            "WEB_RESEARCH_LIBRARY_FILE=never-print",
            "WEB_OPENAI_CALENDAR_MODEL=never-print",
            "WEB_OPENAI_CALENDAR_KEY_FILE=never-print",
            "WEB_OPENAI_CALENDAR_RESERVE_MICROUSD=",
            "FUTURE_KEY=never-print",
        ]
        with patch.object(trx, "systemctl") as ctl, patch.object(trx, "record") as record:
            for value in [*cases, "\n".join(cases[1:4])]:
                config = runtime.ENV + value + "\n"
                runtime.CONFIG.write_text(config)
                for check in (
                    lambda: cli.preflight(args, legacy),
                    lambda: trx.apply(legacy, rollback=True),
                    lambda: trx.activate({"target": legacy}),
                    lambda: runtime.switch(legacy),
                ):
                    with self.subTest(value=value), redirect_stdout(StringIO()) as out:
                        with self.assertRaisesRegex(ValueError, "v1.0.0 unknown keys") as error:
                            check()
                        for key in value.splitlines():
                            self.assertIn(key.split("=")[0], str(error.exception))
                        self.assertNotIn("never-print", str(error.exception) + out.getvalue())
                        self.assertEqual(trx.current(), REV)
                        self.assertEqual(runtime.CONFIG.read_text(), config)
            record.assert_not_called()
            ctl.assert_not_called()
        runtime.CONFIG.write_text(runtime.ENV + "WEB_PUBLIC_ORIGIN=https://synthetic.invalid\n")
        with redirect_stdout(StringIO()):
            cli.preflight(args, legacy)
        runtime.switch(legacy)
        self.assertEqual(trx.current(), legacy)

    @contextmanager
    def surviving_child(self, path):
        with path.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            child = subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", "import sys; sys.stdin.read()"],
                stdin=subprocess.PIPE,
                pass_fds=(lock.fileno(),),
            )
        try:
            self.assertIsNone(child.poll())
            yield
        finally:
            child.communicate(timeout=10)
            self.assertEqual(child.returncode, 0)

    def test_inherited_execution_lock_fences_drain_backup_and_recovery_after_terminal_jobs(self):
        queue = self.path / "data/replay/finance-state/backtests"
        queue.mkdir(parents=True)
        with closing(sqlite3.connect(queue / "jobs.sqlite3")) as db, db:
            db.executescript(
                "CREATE TABLE jobs(status TEXT); CREATE TABLE job_leases(id INT);"
                "INSERT INTO jobs VALUES ('succeeded'),('failed');"
            )
        tx = "a" * 32
        with patch.object(runtime.os, "sync"), redirect_stdout(StringIO()) as out:
            runtime.backup(tx)
            expected = out.getvalue().strip()
            for filename in ("publishing-1.lock", "publishing-2.lock", "lease-3.lock"):
                path = queue / filename
                path.touch()
                with self.subTest(filename=filename), self.surviving_child(path):
                    self.assertFalse(runtime.quiescent())
                    with self.assertRaisesRegex(ValueError, "child processes"):
                        runtime.backup("b" * 32)
                    self.assertFalse(runtime.snapshot("b" * 32).exists())
                    with self.assertRaisesRegex(ValueError, "child processes"):
                        runtime.restore(tx, expected)
                    self.assertFalse((runtime.snapshot(tx) / "failed-data").exists())
                    self.assertTrue(path.exists())
                self.assertTrue(runtime.quiescent())
            runtime.backup("b" * 32)
            runtime.restore(tx, expected)
            self.assertFalse(path.exists())
            self.assertEqual(runtime.snapshot_index(runtime.snapshot(tx), ("data",)), expected)

    def test_lifetime_and_execution_locks_held_during_copy_and_exchange(self):
        queue = self.path / "data/replay/finance-state/backtests"
        queue.mkdir(parents=True)
        worker = queue / "worker.lock"
        job = queue / "publishing-1.lock"
        worker.touch()
        job.touch()
        tx = "e" * 32
        with worker.open("rb") as idle:
            fcntl.flock(idle, fcntl.LOCK_SH)
            self.assertTrue(runtime.quiescent())
            with self.assertRaisesRegex(ValueError, "stop backtest workers"):
                runtime.backup(tx)

        def excluded(path):
            with path.open("rb") as lock, self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        copytree = shutil.copytree
        rename = Path.rename
        events = []

        def copying(source, target, *args, **kwargs):
            if source == self.path / "data":
                excluded(worker)
                excluded(job)
                events.append("copy")
            return copytree(source, target, *args, **kwargs)

        def exchanging(source, target):
            if source == self.path / "data" or target == self.path / "data":
                for guard in (worker, job):
                    excluded(source / guard.relative_to(self.path / "data"))
                events.append("rename")
            return rename(source, target)

        with (
            patch.object(runtime.os, "sync"),
            patch.object(shutil, "copytree", copying),
            patch.object(Path, "rename", exchanging),
            redirect_stdout(StringIO()) as out,
        ):
            runtime.backup(tx)
            runtime.restore(tx, out.getvalue().strip())
        self.assertEqual(events, ["copy", "rename", "rename"])

    def test_interrupted_swap_rechecks_failed_staging_and_installed_trees(self):
        relative = Path("replay/finance-state/backtests/lease-1.lock")
        current = self.path / "data"
        (current / relative).parent.mkdir(parents=True)
        (current / relative).touch()
        tx = "c" * 32
        backup = runtime.snapshot(tx)
        kept = backup / "failed-data"
        staging = backup / "restore/data"
        rename = Path.rename

        def interrupt(source, target):
            if source == staging:
                raise InterruptedError
            return rename(source, target)

        with patch.object(runtime.os, "sync"), redirect_stdout(StringIO()) as out:
            runtime.backup(tx)
            expected = out.getvalue().strip()
            (current / "changed").touch()
            with patch.object(Path, "rename", interrupt), self.assertRaises(InterruptedError):
                runtime.restore(tx, expected)
            for tree in (kept, staging, backup / "data"):
                with self.surviving_child(tree / relative):
                    with self.assertRaisesRegex(ValueError, "child processes"):
                        runtime.restore(tx, expected)
                    self.assertFalse(current.exists())
            runtime.restore(tx, expected)
            with self.surviving_child(current / relative):
                with self.assertRaisesRegex(ValueError, "child processes"):
                    runtime.restore(tx, expected)
            runtime.restore(tx, expected)
            self.assertTrue((kept / "changed").exists())
            self.assertEqual(runtime.snapshot_index(backup, ("data",)), expected)

    def test_ambiguous_or_unsafe_queue_guards_refuse_maintenance(self):
        queue = self.path / "data/replay/finance-state/backtests"
        queue.mkdir(parents=True)
        guard = queue / "lease-1.lock"
        for create in (
            lambda: guard.symlink_to(runtime.CONFIG),
            lambda: guard.hardlink_to(runtime.CONFIG),
            lambda: os.mkfifo(guard),
        ):
            create()
            with self.assertRaisesRegex(ValueError, "unsafe backtest lock"):
                runtime.quiescent()
            guard.unlink()
        guard.touch()
        (queue / "publishing-1.lock").touch()
        with self.assertRaisesRegex(ValueError, "conflicting backtest locks"):
            runtime.backup("c" * 32)

    def test_entire_data_tree_requires_both_queues_and_exclusive_inbox(self):
        from research_service_config import locked

        data = self.path / "data"
        tx = "a" * 32
        with patch.object(runtime.os, "sync"), redirect_stdout(StringIO()) as out:
            runtime.backup(tx)
            expected = out.getvalue().strip()
            for root in (data, data / "replay"):
                queue = root / "finance-state/backtests"
                queue.mkdir(parents=True)
                for name in ("worker.lock", "lease-1.lock", "publishing-2.lock"):
                    guard = queue / name
                    guard.touch()
                    with self.surviving_child(guard):
                        self.assertEqual(runtime.quiescent(), name == "worker.lock")
                        with self.assertRaisesRegex(ValueError, "stop backtest workers"):
                            runtime.backup("b" * 32)
                        with self.assertRaisesRegex(ValueError, "stop backtest workers"):
                            runtime.restore(tx, expected)
            with locked(data / runtime.INBOX):
                with self.assertRaisesRegex(ValueError, "stop research services"):
                    runtime.backup("b" * 32)
                with self.assertRaisesRegex(ValueError, "stop research services"):
                    runtime.restore(tx, expected)
            self.assertFalse((runtime.snapshot(tx) / "failed-data").exists())
            self.assertFalse(runtime.snapshot("b" * 32).exists())

    def test_coordinator_lock_and_claim_history_protect_stopped_snapshot_and_rollback(self):
        data = self.path / "data"
        control = data / "research/drive-colab"
        control.mkdir(mode=0o700)
        ledger = control / "colab-tasks-v1.sqlite"
        ledger.write_bytes(b"synthetic release")
        tx = "b" * 32
        with patch.object(runtime.os, "sync"):
            expected = self.stopped_backup(tx)
            fd = os.open(control, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(ValueError, "stop research services"):
                    runtime.backup("a" * 32)
                with self.assertRaisesRegex(ValueError, "stop research services"):
                    runtime.restore(tx, expected)
            finally:
                os.close(fd)
            ledger.write_bytes(b"synthetic updated claim")
            with self.assertRaisesRegex(ValueError, "Drive coordinator changed"):
                runtime.restore(tx, expected)
            self.assertEqual(ledger.read_bytes(), b"synthetic updated claim")
            self.assertFalse((runtime.snapshot(tx) / "failed-data").exists())
            ledger.write_bytes(b"synthetic release")
            with runtime.guard_data(data) as verify:
                control.rename(data / "research/retired")
                with self.assertRaisesRegex(ValueError, "Drive coordinator changed"):
                    verify()
                (data / "research/retired").rename(control)
            runtime.restore(tx, expected)
            self.assertEqual(ledger.read_bytes(), b"synthetic release")

    def backtest_database(self, relative):
        path = self.path / "data" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        schema = REPO / "finance/sql/backtest-queue.sql"
        # The source-only host checks have no submodules.
        sql = (
            schema.read_text()
            if schema.is_file()
            else """
            CREATE TABLE jobs(id INTEGER PRIMARY KEY AUTOINCREMENT,idem TEXT UNIQUE,
                request TEXT,status TEXT DEFAULT 'queued',attempt INTEGER DEFAULT 0,
                summary TEXT,error TEXT,created_at TEXT);
            CREATE TABLE job_leases(job_id INTEGER PRIMARY KEY,expires_at_ms INTEGER);
        """
        )
        with closing(sqlite3.connect(path)) as db:
            db.executescript(sql)
        return path

    def test_rollback_refuses_new_jobs_cancellations_and_reused_numbers_on_either_root(self):
        data = self.path / "data"
        inode = data.stat().st_ino
        changes = (
            "UPDATE jobs SET idem='other'",
            "UPDATE jobs SET request='changed'",
            "UPDATE jobs SET status='succeeded',summary='{}'",
            "UPDATE jobs SET attempt=2",
            "UPDATE jobs SET status='failed',error='job_cancelled',summary=NULL",
            "INSERT INTO jobs(idem,request,status,error) VALUES('second','{}','failed','job_cancelled')",
            "DELETE FROM jobs WHERE id=2",
            "INSERT INTO jobs(idem,request) VALUES('removed','{}'); DELETE FROM jobs WHERE id=3",
            "INSERT INTO jobs(idem,request) VALUES('pending','{}')",
        )
        for root, relative in enumerate(runtime.QUEUES):
            path = self.backtest_database(relative)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("INSERT INTO jobs(idem,request,status) VALUES('initial','{}','failed')")
            for case, sql in enumerate(changes):
                tx = f"{root * 100 + case:032x}"
                with (
                    self.subTest(path=relative, change=case),
                    patch.object(runtime.os, "sync"),
                    redirect_stdout(StringIO()) as out,
                ):
                    runtime.backup(tx)
                    expected = out.getvalue().strip()
                    with closing(sqlite3.connect(path)) as db:
                        db.executescript(sql)
                        rows = db.execute("SELECT * FROM jobs ORDER BY id").fetchall()
                    with self.assertRaisesRegex(ValueError, "backtest jobs changed"):
                        runtime.restore(tx, expected)
                    self.assertEqual(data.stat().st_ino, inode)
                    with closing(sqlite3.connect(path)) as db:
                        self.assertEqual(
                            db.execute("SELECT * FROM jobs ORDER BY id").fetchall(), rows
                        )
                    self.assertFalse((runtime.snapshot(tx) / "failed-data").exists())
                    self.assertEqual(
                        runtime.snapshot_index(runtime.snapshot(tx), ("data",)), expected
                    )
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(
                    "UPDATE jobs SET status='failed',error='job_cancelled' WHERE status='queued'"
                )

    def test_empty_queue_initialization_and_wal_checkpoint_allow_an_unchanged_restore(self):
        tx = "a" * 32
        path = self.backtest_database(runtime.JOBS)
        with patch.object(runtime.os, "sync"), redirect_stdout(StringIO()) as out:
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
                with db:
                    db.execute("INSERT INTO jobs(idem,request,status) VALUES('same','{}','failed')")
                self.assertGreater(Path(str(path) + "-wal").stat().st_size, 0)
                runtime.backup(tx)
                expected = out.getvalue().strip()
                empty = self.backtest_database(Path("replay") / runtime.JOBS)
                db.execute("BEGIN IMMEDIATE")
                with self.assertRaisesRegex(ValueError, "stop backtest writers"):
                    runtime.restore(tx, expected)
                db.rollback()
                with db:
                    db.execute("INSERT INTO job_leases VALUES(1,1)")
                with self.assertRaisesRegex(ValueError, "active backtest lease"):
                    runtime.restore(tx, expected)
                with db:
                    db.execute("DELETE FROM job_leases")
                self.assertEqual(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)
            rename = Path.rename

            def swap(source, target):
                if source == self.path / "data":
                    for file in (path, empty):
                        with closing(sqlite3.connect(file, timeout=0)) as writer:
                            with self.assertRaises(sqlite3.OperationalError):
                                writer.execute("BEGIN IMMEDIATE")
                return rename(source, target)

            with patch.object(Path, "rename", swap):
                runtime.restore(tx, expected)
            runtime.restore(tx, expected)
        self.assertFalse(empty.exists())
        self.assertEqual(runtime.snapshot_index(runtime.snapshot(tx), ("data",)), expected)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(
                db.execute("SELECT idem,status FROM jobs").fetchall(), [("same", "failed")]
            )

    def test_recovery_halts_before_switch_even_after_first_rename(self):
        tx = "b" * 32
        data = self.path / "data"
        path = self.backtest_database(runtime.JOBS)
        archive = runtime.snapshot(tx)
        rename = Path.rename

        def interrupt(source, target):
            if target == data:
                raise InterruptedError
            return rename(source, target)

        with patch.object(runtime.os, "sync"), redirect_stdout(StringIO()) as out:
            runtime.backup(tx)
            expected = out.getvalue().strip()
            with patch.object(Path, "rename", interrupt), self.assertRaises(InterruptedError):
                runtime.restore(tx, expected)
        self.assertFalse(data.exists())
        prior = archive / "failed-data" / path.relative_to(data)
        with closing(sqlite3.connect(prior)) as db, db:
            db.execute(
                "INSERT INTO jobs(idem,request,status,error) VALUES('new','{}','failed','job_cancelled')"
            )
        change = dict(
            id=tx, phase="restoring", previous=OLD, target=REV, new_schema=True, backup=expected
        )
        events = []
        self.replace(
            trx,
            PENDING=self.path / "pending.json",
            verify=lambda *_: None,
            systemctl=lambda action, *_: events.append(action),
            barrier=lambda *_: None,
        )

        def helper(action, *args):
            events.append(action)
            self.assertEqual(action, "restore")
            runtime.restore(*args)

        # Simulate only the privileged journal sink on the unprivileged test host.
        self.replace(
            host,
            helper=helper,
            save=lambda path, body, mode: path.write_text(json.dumps(body)),
        )
        with (
            redirect_stdout(StringIO()),
            self.assertRaisesRegex(ValueError, "backtest jobs changed"),
        ):
            trx.recover(change)
        self.assertEqual(events, ["stop", "restore"])
        self.assertEqual(json.loads(trx.PENDING.read_bytes())["phase"], "restoring")
        self.assertFalse(data.exists())
        self.assertTrue(prior.exists())
        self.assertEqual(runtime.snapshot_index(archive, ("data",)), expected)

    def research_inbox(self):
        path = self.path / "data" / runtime.REQUESTS
        path.touch(mode=0o600)
        schema = REPO / "finance/sql/research-requests.sql"
        # The offline Python job checks out the parent only.
        sql = schema.read_text() if schema.is_file() else """
            CREATE TABLE requests(digest TEXT PRIMARY KEY,research_id TEXT,version INTEGER,
                canonical TEXT,created INTEGER,UNIQUE(research_id,version)) STRICT;
            CREATE TABLE controls(digest TEXT,revision INTEGER,action TEXT,value INTEGER,
                created INTEGER,PRIMARY KEY(digest,revision)) STRICT;
            CREATE TABLE summaries(digest TEXT PRIMARY KEY,revision INTEGER,snapshot TEXT) STRICT;
        """
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(sql)
            db.execute("INSERT INTO requests VALUES('fixture','synthetic',1,'{}',1)")
        return path

    @contextmanager
    def sqlite_maintenance(self, journal):
        with tempfile.TemporaryDirectory() as temp, ExitStack() as controls:
            root = Path(temp)
            controls.enter_context(patch.object(self, "path", root))
            controls.enter_context(
                patch.multiple(
                    runtime,
                    ROOT=root,
                    CONFIG=root / "config/runtime.env",
                    ACTIVE=root / "current",
                    RELEASES=root / "releases",
                )
            )
            controls.enter_context(patch.object(runtime.os, "sync"))
            runtime.init()
            for relative in (*runtime.QUEUES, runtime.REQUESTS):
                path = (
                    self.research_inbox()
                    if relative == runtime.REQUESTS
                    else self.backtest_database(relative)
                )
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode=" + journal).fetchone(), (journal,))
            yield root / "data"

    @contextmanager
    def sqlite_peer(self, tree, relative):
        # Opening a connection without executing SQL is not equivalent to a
        # queried idle connection in WAL mode. Advance only at explicit barriers.
        sql = (
            "INSERT INTO controls VALUES('fixture',1,'cancel',0,2)"
            if relative == runtime.REQUESTS
            else "INSERT INTO jobs(idem,request,status) VALUES('late','{}','failed')"
        )
        client = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], timeout=0)
print("opened", flush=True)
for line in sys.stdin:
    cmd = line.strip()
    try:
        if cmd in ("read", "reader"):
            if cmd == "reader":
                db.execute("BEGIN")
            db.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        elif cmd in ("begin", "write"):
            db.execute("BEGIN IMMEDIATE")
            db.execute(sys.argv[2])
            if cmd == "write":
                db.commit()
        elif cmd == "commit":
            db.commit()
        elif cmd == "rollback":
            db.rollback()
        else:
            raise AssertionError
        print(cmd, flush=True)
    except sqlite3.Error as error:
        db.rollback()
        print(error.sqlite_errorname, flush=True)
db.close()
"""
        with subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", client, tree / relative, sql],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        ) as child:
            self.assertEqual(child.stdout.readline().strip(), "opened")

            def run(command):
                child.stdin.write(command + "\n")
                child.stdin.flush()
                result = child.stdout.readline().strip()
                self.assertTrue(result)
                return result

            try:
                yield run
            finally:
                child.communicate(timeout=10)
                self.assertEqual(child.returncode, 0)

    def stopped_backup(self, tx):
        with redirect_stdout(StringIO()) as out:
            runtime.backup(tx)
        expected = out.getvalue().strip()
        self.assertEqual(runtime.snapshot_index(runtime.snapshot(tx), ("data",)), expected)
        return expected

    def test_sqlite_writers_excluded_across_backup_index_copy_and_sync(self):
        tx = "d" * 32
        for journal in ("delete", "wal"):
            with self.subTest(journal=journal), self.sqlite_maintenance(journal) as data:
                with ExitStack() as stack:
                    peers = [
                        stack.enter_context(self.sqlite_peer(data, relative))
                        for relative in (*runtime.QUEUES, runtime.REQUESTS)
                    ]
                    events = []
                    index, copytree = runtime.snapshot_index, shutil.copytree

                    def blocked(phase):
                        events.append(phase)
                        for peer in peers:
                            self.assertEqual(peer("read"), "read")
                            self.assertEqual(peer("write"), "SQLITE_BUSY")

                    def indexing(base, *args, **kwargs):
                        first = base == runtime.ROOT and not events
                        if first:
                            blocked("before")
                        result = index(base, *args, **kwargs)
                        if first:
                            blocked("after")
                        return result

                    def copying(source, *args, **kwargs):
                        result = copytree(source, *args, **kwargs)
                        if source == data:
                            blocked("copy")
                        return result

                    with (
                        patch.object(runtime, "snapshot_index", indexing),
                        patch.object(shutil, "copytree", copying),
                        patch.object(runtime.os, "sync", lambda: blocked("sync")),
                    ):
                        expected = self.stopped_backup(tx)
                    self.assertEqual(events, ["before", "after", "copy", "sync"])
                    for peer in peers:
                        self.assertEqual(peer("begin"), "begin")
                        self.assertEqual(peer("rollback"), "rollback")
                runtime.restore(tx, expected)

    def test_old_handles_before_and_through_rename_cannot_silently_commit(self):
        tx = "f" * 32
        for journal in ("delete", "wal"):
            with self.subTest(journal=journal), self.sqlite_maintenance(journal) as data:
                expected = self.stopped_backup(tx)
                kept = runtime.snapshot(tx) / "failed-data"
                for relative in (*runtime.QUEUES, runtime.REQUESTS):
                    with self.subTest(relative=relative), self.sqlite_peer(data, relative) as peer:
                        if journal == "wal":
                            for queried in (False, True):
                                if queried:
                                    self.assertEqual(peer("read"), "read")
                                with self.assertRaisesRegex(ValueError, "stop .* writers"):
                                    runtime.restore(tx, expected)
                                self.assertFalse(kept.exists())
                        for cmd in ("reader", "begin"):
                            self.assertEqual(peer(cmd), cmd)
                            with self.assertRaisesRegex(ValueError, "stop .* writers"):
                                runtime.restore(tx, expected)
                            self.assertFalse(kept.exists())
                            self.assertEqual(peer("rollback"), "rollback")

                rename = Path.rename
                with ExitStack() as stack:
                    events, peers = [], []

                    def exchange(source, target):
                        if source == data:
                            for relative in (*runtime.QUEUES, runtime.REQUESTS):
                                peer = stack.enter_context(self.sqlite_peer(data, relative))
                                peers.append(peer)
                                self.assertEqual(peer("write"), "SQLITE_BUSY")
                                # Also retain a connection which has never issued a query.
                                peers.append(stack.enter_context(self.sqlite_peer(data, relative)))
                        if source == data or target == data:
                            events.append("old" if source == data else "new")
                            for peer in peers[::2]:
                                self.assertEqual(peer("write"), "SQLITE_BUSY")
                        result = rename(source, target)
                        for peer in peers[::2]:
                            self.assertEqual(peer("write"), "SQLITE_BUSY")
                        return result

                    with patch.object(Path, "rename", exchange):
                        if journal == "wal":
                            with self.assertRaisesRegex(ValueError, "stop .* writers"):
                                runtime.restore(tx, expected)
                            self.assertEqual(events, ["old"])
                            self.assertFalse(data.exists())
                            with self.assertRaisesRegex(ValueError, "stop .* writers"):
                                runtime.restore(tx, expected)
                        else:
                            runtime.restore(tx, expected)
                            self.assertEqual(events, ["old", "new"])
                            for peer in peers:
                                self.assertRegex(peer("write"), "^SQLITE_READONLY")
                self.assertTrue(kept.is_dir())
                runtime.restore(tx, expected)
                runtime.restore(tx, expected)

    def test_retry_guards_every_retained_db_before_and_after_second_rename(self):
        tx = "f" * 32
        for journal in ("delete", "wal"):
            for after in (False, True):
                with (
                    self.subTest(journal=journal, installed=after),
                    self.sqlite_maintenance(journal) as data,
                ):
                    expected = self.stopped_backup(tx)
                    archive = runtime.snapshot(tx)
                    kept = archive / "failed-data"
                    rename = Path.rename

                    def interrupt(source, target):
                        if target == data:
                            if after:
                                rename(source, target)
                            raise InterruptedError
                        return rename(source, target)

                    with patch.object(Path, "rename", interrupt), self.assertRaises(InterruptedError):
                        runtime.restore(tx, expected)
                    for relative in (*runtime.QUEUES, runtime.REQUESTS):
                        with self.sqlite_peer(kept, relative) as peer:
                            self.assertEqual(peer("begin"), "begin")
                            with self.assertRaisesRegex(ValueError, "stop .* writers"):
                                runtime.restore(tx, expected)
                            self.assertEqual(data.exists(), after)
                            self.assertEqual(peer("rollback"), "rollback")
                    runtime.restore(tx, expected)
                    runtime.restore(tx, expected)
                    with self.sqlite_peer(kept, runtime.REQUESTS) as peer:
                        self.assertEqual(peer("begin"), "begin")
                        with self.assertRaisesRegex(ValueError, "stop research writers"):
                            runtime.restore(tx, expected)
                        self.assertEqual(peer("commit"), "commit")
                    with self.assertRaisesRegex(ValueError, "research inbox changed"):
                        runtime.restore(tx, expected)
                    self.assertEqual(runtime.snapshot_index(archive, ("data",)), expected)

    def test_database_guard_loss_never_publishes_a_backup_or_completes_a_swap(self):
        tx = "a" * 32
        with self.sqlite_maintenance("wal") as data:
            expected = self.stopped_backup(tx)
            archive = runtime.snapshot(tx)
            popen, rename = subprocess.Popen, Path.rename
            workers = {}

            def launch(command, **kwargs):
                child = popen(command, **kwargs)
                if command[-1] in ("backup", "restore"):
                    workers[Path(command[-2])] = child
                return child

            def stop_guard():
                guard = workers[data]
                guard.kill()
                self.assertNotEqual(guard.wait(timeout=10), 0)

            def crash(source, target):
                result = rename(source, target)
                if source == data:
                    stop_guard()
                return result

            with patch.object(subprocess, "Popen", launch):
                with patch.object(runtime.os, "sync", stop_guard), redirect_stdout(StringIO()) as out:
                    with self.assertRaisesRegex(ValueError, "database guard exited"):
                        runtime.backup("b" * 32)
                    self.assertEqual(out.getvalue(), "")
                    self.assertFalse((runtime.snapshot("b" * 32) / "checksums.json").exists())
                with patch.object(Path, "rename", crash), self.assertRaisesRegex(
                    ValueError, "database guard exited"
                ):
                    runtime.restore(tx, expected)
            self.assertFalse(data.exists())
            self.assertTrue((archive / "failed-data").exists())
            self.assertEqual(runtime.snapshot_index(archive, ("data",)), expected)
            runtime.restore(tx, expected)
            runtime.restore(tx, expected)

    def test_missing_file_leases_only_block_wal_physical_restore(self):
        with (
            patch.object(runtime.signal, "signal") as install_handler,
            patch.object(runtime.fcntl, "fcntl", side_effect=OSError) as unsupported,
        ):
            for journal, backup, expected in (
                ("delete", False, "held"),
                ("wal", True, "held"),
                ("wal", False, "lease"),
            ):
                with self.sqlite_maintenance(journal) as data, redirect_stdout(StringIO()) as out:
                    with patch.object(sys, "stdin", StringIO("check\n")):
                        runtime.hold_databases(data, backup)
                    self.assertEqual(out.getvalue().strip(), expected)
            install_handler.assert_called_once_with(runtime.signal.SIGIO, runtime.signal.SIG_IGN)
            unsupported.assert_called_once()

    def test_reentered_queue_ignores_only_checkpoint_layout(self):
        with self.sqlite_maintenance("wal") as data:
            path = data / runtime.JOBS
            tx = "a" * 32
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE review_log (n INTEGER)")
                with db:
                    db.execute("INSERT INTO review_log VALUES (1)")
                self.assertGreater(Path(str(path) + "-wal").stat().st_size, 0)
                expected = self.stopped_backup(tx)
            runtime.restore(tx, expected)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT * FROM review_log").fetchall(), [(1,)])
                self.assertEqual(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)
            runtime.restore(tx, expected)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE review_log SET n=2")
            with self.assertRaisesRegex(ValueError, "verify restored state before restart"):
                runtime.restore(tx, expected)

    def test_restore_preserves_newer_inbox_including_cancel_pause_and_zero_budget(self):
        path = self.research_inbox()
        before = path.parent.stat().st_ino
        for revision, action in enumerate(("pause", "resume", "lower_budget", "cancel"), 1):
            tx = str(revision) * 32
            with patch.object(runtime.os, "sync"), redirect_stdout(StringIO()) as out:
                runtime.backup(tx)
                expected = out.getvalue().strip()
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("INSERT INTO controls VALUES('fixture',?,?,0,?)",
                               (revision, action, revision))
                with self.assertRaisesRegex(ValueError, "research inbox changed"):
                    runtime.restore(tx, expected)
                self.assertEqual(path.parent.stat().st_ino, before)
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(
                        db.execute("SELECT revision,action,value FROM controls ORDER BY revision DESC LIMIT 1").fetchone(),
                        (revision, action, 0),
                    )
                self.assertFalse((runtime.snapshot(tx) / "failed-data").exists())
                self.assertEqual(runtime.snapshot_index(runtime.snapshot(tx), ("data",)), expected)

    def test_inbox_writer_excluded_and_wal_checkpoint_preserves_compatible_restore(self):
        path = self.research_inbox()
        tx = "a" * 32
        with patch.object(runtime.os, "sync"), redirect_stdout(StringIO()) as out:
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
                with db:
                    db.execute("INSERT INTO summaries VALUES('fixture',0,'{}')")
                self.assertGreater(Path(str(path) + "-wal").stat().st_size, 0)
                runtime.backup(tx)
                expected = out.getvalue().strip()
                db.execute("BEGIN IMMEDIATE")
                with self.assertRaisesRegex(ValueError, "stop research writers"):
                    runtime.backup("b" * 32)
                with self.assertRaisesRegex(ValueError, "stop research writers"):
                    runtime.restore(tx, expected)
                db.rollback()
                self.assertEqual(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)
            runtime.restore(tx, expected)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT snapshot FROM summaries").fetchone(), ("{}",))
            runtime.restore(tx, expected)
            self.assertEqual(runtime.snapshot_index(runtime.snapshot(tx), ("data",)), expected)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE summaries SET snapshot='changed'")
            with self.assertRaisesRegex(ValueError, "research inbox changed"):
                runtime.restore(tx, expected)

    def test_replay_downgrade_requires_last_reviewed_upgrade_and_intact_data(self):
        state = self.path / "state"
        state.mkdir()
        history = state / "history.json"
        self.replace(trx, STATE=state, HISTORY=history)
        prior = dict(
            id="d" * 32, previous=trx.LEGACY, target=REV, backup="e" * 64,
            web_data="f" * 64, result="accepted", new_schema=True, rollback=False,
        )
        history.write_text(json.dumps([prior]))
        columns = ("id", "previous", "target", "backup", "web_data")
        proof = {key: prior[key] for key in columns}
        approval = state / f"reconciled-{prior['id']}.json"
        ledger = [("20261213000000", "9" * 96), trx.AUDIT_MIGRATION]
        self.replace(trx, schema=lambda sha: (ledger[0][0], []))
        self.replace(host, trusted=lambda path: self.assertEqual(path, state))

        def verify(applied=ledger):
            return trx.reviewed_snapshot(REV, trx.LEGACY, applied)

        with self.assertRaisesRegex(ValueError, "incompatible migration"):
            verify()
        approval.write_text(json.dumps(proof))
        approval.chmod(0o600)
        # Model only root ownership here. The guest exercises real root files.
        original = Path.lstat

        def owned(path):
            info = original(path)
            return type("Metadata", (), dict(
                st_mode=info.st_mode, st_nlink=info.st_nlink, st_uid=0,
                st_size=info.st_size, st_mtime=info.st_mtime,
            ))()

        with patch.object(Path, "lstat", owned), patch.object(host, "helper") as helper:
            helper.return_value = prior["web_data"]
            self.assertEqual(verify(), proof)
            helper.assert_called_with("verify-archive", prior["id"], prior["backup"])
            macro = ledger + [trx.MACRO_MIGRATION]
            self.assertEqual(verify(macro), proof | {"layout": "macro"})
            helper.assert_any_call("web-data", "macro", capture=True)
            usage = macro + [trx.USAGE_MIGRATION]
            self.assertEqual(verify(usage), proof | {"layout": "usage"})
            helper.assert_any_call("web-data", "usage", capture=True)
            for invalid in (
                [ledger[0], trx.MACRO_MIGRATION],
                ledger + [(trx.MACRO_MIGRATION[0], "0" * 96)],
                [ledger[0], (trx.AUDIT_MIGRATION[0], "0" * 96), trx.MACRO_MIGRATION],
                ledger + [("20261226003000", "1" * 96), trx.MACRO_MIGRATION],
                macro + [("20261227000000", "2" * 96)],
                ledger + [trx.USAGE_MIGRATION],
                macro + [(trx.USAGE_MIGRATION[0], "0" * 96)],
                ledger + [(trx.MACRO_MIGRATION[0], "0" * 96), trx.USAGE_MIGRATION],
                usage + [("20261229000000", "3" * 96)],
                [ledger[0], ("20261215000000", "4" * 96), *usage[1:]],
            ):
                with self.subTest(applied=invalid), self.assertRaisesRegex(ValueError, "incompatible migration"):
                    verify(invalid)
            helper.return_value = "b" * 64
            with self.assertRaisesRegex(ValueError, "incompatible migration"):
                verify()
            with self.assertRaisesRegex(ValueError, "incompatible migration"):
                verify(macro)
            with self.assertRaisesRegex(ValueError, "incompatible migration"):
                verify(usage)
            helper.return_value = prior["web_data"]
            approval.write_text(json.dumps(proof | {"layout": "audit"}))
            with self.assertRaisesRegex(ValueError, "incompatible migration"):
                verify(macro)
            with self.assertRaisesRegex(ValueError, "incompatible migration"):
                verify(usage)
            for change in ({"backup": "0"*64}, {"target": OLD}, {"id": "0"*32}):
                approval.write_text(json.dumps(proof | change))
                with self.assertRaisesRegex(ValueError, "incompatible migration"):
                    verify()
            approval.write_text(json.dumps(proof))
            os.utime(approval, (1, 1))
            with self.assertRaisesRegex(ValueError, "incompatible migration"):
                verify()
            with self.assertRaisesRegex(ValueError, "incompatible migration"):
                verify(macro)
            os.utime(approval)
            history.write_text(json.dumps([prior, prior | {"result": "recovered"}]))
            with self.assertRaisesRegex(ValueError, "incompatible migration"):
                verify()

    def test_replay_checks_macro_before_excluding_only_the_empty_new_table(self):
        with (
            patch.object(runtime, "settings", return_value={}),
            patch.object(runtime.subprocess, "check_output", return_value=b"f") as probe,
            patch.object(runtime.subprocess, "Popen") as dump,
        ):
            with self.assertRaisesRegex(ValueError, "reconcile manually"):
                runtime.web_data("macro")
            dump.assert_not_called()
            query = probe.call_args.args[0][-1]
            self.assertIn("NOT EXISTS (SELECT FROM app.macro_evidence)", query)
            self.assertIn("NOT EXISTS (SELECT FROM app.subaccount_execution_audit)", query)
            self.assertIn("NOT (SELECT is_called FROM app.subaccount_execution_audit_audit_id_seq)", query)
            with self.assertRaisesRegex(ValueError, "usage activity"):
                runtime.web_data("usage")
            dump.assert_not_called()
            query = probe.call_args.args[0][-1]
            self.assertIn("NOT EXISTS (SELECT FROM app.openai_daily_usage)", query)
            self.assertIn("to_regclass('app.openai_usage_30d')", query)
            self.assertIn("NOT EXISTS (SELECT FROM app.macro_evidence)", query)
            self.assertIn("NOT EXISTS (SELECT FROM app.subaccount_execution_audit)", query)
            self.assertIn("NOT (SELECT is_called FROM app.subaccount_execution_audit_audit_id_seq)", query)
            probe.return_value = b"t"
            for layout in ("legacy", "audit", "macro", "usage"):
                with self.subTest(layout=layout):
                    process = dump.return_value.__enter__.return_value
                    process.stdout = BytesIO(b"budget")
                    process.wait.return_value = 0
                    self.assertEqual(runtime.web_data(layout), hashlib.sha256(b"budget").hexdigest())
                    args = dump.call_args.args[0]
                    if layout != "usage":
                        self.assertIn("to_regclass('app.openai_daily_usage') IS NULL", probe.call_args.args[0][-1])
                    self.assertEqual("--exclude-table=app.macro_evidence" in args, layout in ("macro", "usage"))
                    self.assertEqual("--exclude-table=app.openai_daily_usage" in args, layout == "usage")
                    self.assertNotIn("--exclude-table=app.market_calendar_external", args)
                    self.assertNotIn("--exclude-table=app.market_calendar_budget", args)

    def test_replay_rechecks_both_stopped_clusters_before_switching(self):
        old, new = "1" * 32, "2" * 32
        before, after = runtime.snapshot(old), runtime.snapshot(new)
        args = (old, "a" * 64, new, "b" * 64, "c" * 64)
        with (
            patch.object(runtime, "verify_archive", side_effect=[before, after]),
            patch.object(runtime, "cold_web_data", side_effect=[args[-1], "d" * 64]) as cold,
            patch.object(runtime, "guard_data") as switch,
        ):
            with self.assertRaisesRegex(ValueError, "unknown rollback layout"):
                runtime.restore_postgres(*args, "legacy")
            with self.assertRaisesRegex(ValueError, "stopped PostgreSQL snapshots differ"):
                runtime.restore_postgres(*args, "macro")
            self.assertEqual(
                [call.args for call in cold.call_args_list],
                [(before, "legacy"), (after, "macro")],
            )
            switch.assert_not_called()

    def test_usage_rollback_rejects_a_late_write_before_switch(self):
        old, new = "1" * 32, "2" * 32
        before, after = runtime.snapshot(old), runtime.snapshot(new)
        with (
            patch.object(runtime, "verify_archive", side_effect=[before, after]),
            patch.object(runtime, "cold_web_data", side_effect=["c" * 64, ValueError("usage activity")]) as cold,
            patch.object(runtime, "guard_data") as switch,
        ):
            with self.assertRaisesRegex(ValueError, "usage activity"):
                runtime.restore_postgres(old, "a" * 64, new, "b" * 64, "c" * 64, "usage")
            self.assertEqual([c.args for c in cold.call_args_list], [(before, "legacy"), (after, "usage")])
            switch.assert_not_called()

    def test_incomplete_migration_and_runtime_mutation(self):
        folder = runtime.RELEASES / REV
        migration = folder / "web/migrations"
        migration.mkdir(parents=True)
        service = folder / "fertile/deploy/service.yaml"
        service.parent.mkdir(parents=True)
        names = ["20260101000000", "20260201000000"]
        service.write_text(f'migration_head: "{names[-1]}"\n')
        for key in names:
            (migration / (key + "_business.sql")).write_text(f"SELECT {key};")
        head, rows = trx.schema(REV)
        self.assertEqual(head, names[-1])
        self.assertTrue(trx.validate_schema(REV, rows[:1], allow_new=True))
        self.assertFalse(trx.validate_schema(REV, rows))
        with self.assertRaises(ValueError):
            trx.validate_schema(REV, rows[:1])
        with self.assertRaises(ValueError):
            trx.validate_schema(REV, [(head, "f" * 96)])
        tool = runtime.PLATFORM / REV / "bin/uv"
        tool.parent.mkdir(parents=True)
        tool.write_bytes(b"tool")
        (folder / "runtime").mkdir()
        before = runtime.runtime_seal(folder)
        tool.write_bytes(b"changed")
        self.assertNotEqual(before, runtime.runtime_seal(folder))
        runtime.switch(REV)
        self.assertEqual(trx.current(), REV)
        with self.assertRaises(ValueError):
            runtime.switch("../unsafe")
        self.assertEqual(trx.current(), REV)

    def test_recovery_does_not_replay_writes(self):
        self.replace(trx, PENDING=self.path / "pending.json", STATE=self.path)
        events = []
        for name in (
            "verify",
            "barrier",
            "systemctl",
            "ready",
            "install_units",
            "finish",
            "record",
        ):
            self.stack.enter_context(
                patch.object(
                    trx,
                    name,
                    side_effect=lambda *args, method=name: events.append(
                        (method, *args)
                    ),
                )
            )
        self.replace(host, helper=lambda *args: events.append(args))
        self.replace(trx, current=lambda: OLD)
        change = {
            "id": "e" * 32,
            "previous": OLD,
            "target": REV,
            "new_schema": True,
            "backup": "f" * 64,
        }
        for phase in ("checking", "switching", "restoring"):
            events.clear()
            trx.recover(change | {"phase": phase})
            self.assertLess(
                events.index(("restore", change["id"], change["backup"])),
                events.index(("switch", OLD)),
            )
            self.assertNotIn(("switch", REV), events)
        events.clear()
        trx.recover(change | {"phase": "draining"})
        self.assertFalse(
            any(e[0] in ("restore", "switch") or e[1] == "stop" for e in events)
        )
        events.clear()
        trx.recover(change | {"phase": "accepted"})
        self.assertIn(("ready", REV), events)
        self.assertNotIn(("switch", OLD), events)

    def test_interrupted_rollback_resumes_before_selecting_a_new_target(self):
        state = self.path / "system-state"
        state.mkdir()
        record = state / "installation.json"
        record.write_text(json.dumps({"root": str(self.path)}))
        pending = state / "pending.json"
        original = {"id": "a" * 32, "previous": REV, "target": OLD, "phase": "accepted"}
        pending.write_text(json.dumps(original))
        recovered = []
        self.replace(
            host,
            STATE=state,
            protected=lambda folder: None,
            safe_root=Path,
            lock=lambda *a, **kw: nullcontext(),
            deploy_control=lambda path: path,
            account=lambda: None,
            check_os=lambda *a: ("debian", "12"),
        )
        self.replace(
            cli,
            ROOT_RECORD=record,
            report=lambda sha: self.assertEqual(sha, OLD),
            identifier=lambda args: self.fail("must not select another target"),
        )
        self.replace(
            trx, PENDING=pending, recover=recovered.append, current=lambda: OLD
        )
        with (
            patch.object(os, "geteuid", return_value=0),
            patch.object(sys, "argv", ["fertile", "rollback", "--commit", OLD]),
            patch.object(os, "umask"),
            redirect_stdout(StringIO()),
        ):
            cli.main()
            self.assertEqual(recovered, [original])
            sys.argv.append("--dry-run")
            with self.assertRaisesRegex(ValueError, "中断事务"):
                cli.main()
            self.assertEqual(recovered, [original])


FAKE_APT = """#!{python}
import fcntl, json, sys
from pathlib import Path

here = Path(__file__).resolve().parent
with open(here / "calls", "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
mode = (here / "mode").read_text().strip()
if mode == "broken":
    sys.stderr.write("E: Unable to locate package caddy\\n")
    sys.exit(100)
if mode == "denied":
    sys.stderr.write(
        "E: Could not open lock file /var/lib/dpkg/lock-frontend - open (13: Permission denied)\\n"
        "E: Unable to acquire the dpkg frontend lock (/var/lib/dpkg/lock-frontend), are you root?\\n"
    )
    sys.exit(100)
update = "update" in sys.argv
name, lock = (
    ("lists-lock", "/var/lib/apt/lists/lock") if update else ("lock-frontend", "/var/lib/dpkg/lock-frontend")
)
with open(here / name, "a") as handle:
    try:
        fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder = (here / "holder").read_text().strip()
        second = (
            "E: Unable to lock directory /var/lib/apt/lists/"
            if update
            else "E: Unable to acquire the dpkg frontend lock (" + lock + "), is another process using it?"
        )
        sys.stderr.write(
            "E: Could not get lock " + lock + ". It is held by process " + holder
            + " (unattended-upgr)\\n" + second + "\\n"
        )
        sys.exit(100)
print("apt ok")
"""


class AptLockWait(Workspace):
    """apt-get under a real POSIX lock held by another process (this test)."""

    def setUp(self):
        super().setUp()
        self.bin = self.path / "bin"
        self.bin.mkdir()
        apt = self.bin / "apt-get"
        apt.write_text(FAKE_APT.format(python=sys.executable))
        apt.chmod(0o755)
        (self.bin / "mode").write_text("lock")
        (self.bin / "holder").write_text(str(os.getpid()))
        self.stack.enter_context(patch.dict(host.SAFE, PATH=str(self.bin)))
        self.replace(host, APT_LOCK_WAIT=30, APT_LOCK_POLL=0.05)
        self.stack.enter_context(
            patch.object(host, "launch_environ", return_value={"LANG": "C.UTF-8"})
        )

    def hold(self, name):
        handle = open(self.bin / name, "a")
        self.addCleanup(handle.close)
        fcntl.lockf(handle, fcntl.LOCK_EX)
        return handle

    def calls(self):
        path = self.bin / "calls"
        return [json.loads(row)[-1] for row in path.read_text().splitlines()] if path.exists() else []

    def install(self):
        out = StringIO()
        with redirect_stdout(out), patch.object(sys, "stderr", StringIO()) as err:
            try:
                host.install_dependencies(["caddy"])
            finally:
                self.err = err.getvalue()
        return out.getvalue()

    def test_brief_lock_waits_then_continues(self):
        handle = self.hold("lists-lock")
        timer = threading.Timer(0.4, handle.close)
        self.addCleanup(timer.cancel)
        timer.start()
        out = self.install()
        self.assertIn(f"unattended-upgr（PID {os.getpid()}）正在占用软件包锁，最多等待 30 秒", out)
        self.assertIn("不会删除锁文件、结束进程或停用系统更新", out)
        self.assertEqual(out.count("正在占用软件包锁"), 1)
        self.assertIn("软件包锁已释放，继续执行", out)
        calls = self.calls()
        self.assertGreater(calls.count("update"), 1)
        self.assertEqual(calls[-1], "caddy")
        self.assertNotIn("Could not get lock", self.err)

    def test_persistent_lock_times_out_then_retries_in_place(self):
        self.replace(host, APT_LOCK_WAIT=0.4)
        handle = self.hold("lock-frontend")
        with self.assertRaises(host.AptLockTimeout) as caught:
            self.install()
        message = str(caught.exception)
        self.assertIn(f"unattended-upgr（PID {os.getpid()}）仍在占用", message)
        self.assertIn("原地重试", message)
        calls = self.calls()
        self.assertEqual(calls.count("update"), 1)
        self.assertGreater(calls.count("caddy"), 1)
        # The lock file and its holder are untouched.
        self.assertTrue((self.bin / "lock-frontend").exists())
        self.assertFalse(handle.closed)
        handle.close()
        (self.bin / "calls").unlink()
        out = self.install()
        self.assertNotIn("正在占用软件包锁", out)
        self.assertEqual(self.calls(), ["update", "caddy"])

    def test_wait_budget_is_shared_by_update_and_install(self):
        self.replace(host, APT_LOCK_WAIT=0.5)
        handle = self.hold("lists-lock")
        self.hold("lock-frontend")
        timer = threading.Timer(0.3, handle.close)
        self.addCleanup(timer.cancel)
        timer.start()
        started = time.monotonic()
        with self.assertRaises(host.AptLockTimeout):
            self.install()
        self.assertLess(time.monotonic() - started, 0.5 + 0.4)

    def test_other_apt_failures_are_not_retried(self):
        for mode in ("broken", "denied"):
            with self.subTest(mode=mode):
                (self.bin / "mode").write_text(mode)
                (self.bin / "calls").unlink(missing_ok=True)
                out = StringIO()
                with self.assertRaises(subprocess.CalledProcessError) as caught:
                    with redirect_stdout(out), patch.object(sys, "stderr", StringIO()) as err:
                        host.install_dependencies(["caddy"])
                self.assertEqual(caught.exception.returncode, 100)
                self.assertEqual(self.calls(), ["update"])
                self.assertEqual(out.getvalue(), "")
                self.assertIn("E: ", err.getvalue())

    def bootstrap(self, tail, **env):
        text = (REPO / "install.sh").read_text()
        body = text[text.index("  say() {") : text.index("  apt_wait -o APT::Update")]
        return subprocess.run(
            ["bash", "-c", f"set -Eeuo pipefail\n{body}\n{tail}"],
            env={"PATH": f"{self.bin}:/usr/bin:/bin", "LANG": "C.UTF-8", **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_bootstrap_shell_waits_times_out_and_rejects_other_errors(self):
        handle = self.hold("lists-lock")
        timer = threading.Timer(1, handle.close)
        self.addCleanup(timer.cancel)
        timer.start()
        done = self.bootstrap("apt_wait update\napt_wait install -y python3\necho finished")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"unattended-upgr (PID {os.getpid()}) 正在占用软件包锁，最多等待 600 秒", done.stderr)
        self.assertIn("软件包锁已释放，继续执行。", done.stderr)
        self.assertNotIn("Could not get lock", done.stderr)
        self.assertEqual(self.calls()[-1], "python3")
        self.assertIn("finished", done.stdout)

        self.hold("lock-frontend")
        timeout = self.bootstrap(
            "apt_deadline=$((SECONDS + 1))\napt_wait install -y python3\necho unreachable",
            TERM="linux",
        )
        self.assertEqual(timeout.returncode, 100)
        self.assertIn("Package lock still held by unattended-upgr", timeout.stderr)
        self.assertTrue(timeout.stderr.isascii())
        self.assertNotIn("unreachable", timeout.stdout)
        self.assertTrue((self.bin / "lock-frontend").exists())

        (self.bin / "mode").write_text("broken")
        (self.bin / "calls").unlink()
        broken = self.bootstrap("apt_wait install -y python3")
        self.assertEqual(broken.returncode, 100)
        self.assertIn("Unable to locate package", broken.stderr)
        self.assertNotIn("软件包锁", broken.stderr)
        self.assertEqual(self.calls(), ["python3"])

    def test_plain_terminals_get_ascii_messages(self):
        for env, plain in (
            ({}, False),
            ({"LANG": "C.UTF-8"}, False),
            ({"LC_CTYPE": "en_US.utf8", "LANG": "C"}, False),
            ({"LANG": "C"}, True),
            ({"LANG": "POSIX"}, True),
            ({"LC_ALL": "zh_CN.GB18030", "LANG": "zh_CN.UTF-8"}, True),
            ({"TERM": "linux", "LANG": "zh_CN.UTF-8"}, True),
            ({"TERM": "dumb"}, True),
        ):
            with self.subTest(env=env):
                self.assertIs(host.plain_terminal(env), plain)
        with patch.object(host, "launch_environ", return_value={"LANG": "C"}):
            handle = self.hold("lists-lock")
            timer = threading.Timer(0.3, handle.close)
            self.addCleanup(timer.cancel)
            timer.start()
            out = self.install()
        self.assertTrue(out.isascii())
        self.assertIn(f"unattended-upgr (PID {os.getpid()}) holds the package lock", out)
        # Python rewrites LC_CTYPE when started under LANG=C; the check must
        # still see the locale the caller actually chose.
        probe = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); import admin_host; "
                "print(admin_host.plain_terminal())",
                str(REPO / "scripts"),
            ],
            env={"PATH": os.defpath, "LANG": "C"},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(probe.stdout.strip(), "True")


FAKE_UFW = """#!{python}
import json
from pathlib import Path
import sys

here = Path(__file__).resolve().parent
with (here / "ufw-calls").open("a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
code = int((here / "ufw-code").read_text().strip()) if (here / "ufw-code").exists() else 0
err = (here / "ufw-stderr").read_text() if (here / "ufw-stderr").exists() else ""
out = (here / "ufw-stdout").read_text() if (here / "ufw-stdout").exists() else ""
if err:
    sys.stderr.write(err)
if out:
    sys.stdout.write(out)
sys.exit(code)
"""

FAKE_JOURNALCTL = """#!{python}
from pathlib import Path
import sys

here = Path(__file__).resolve().parent
path = here / "journal-stdout"
if path.exists():
    sys.stdout.write(path.read_text())
sys.exit(0)
"""


class HttpsUfwAndProxyDiagnostics(Workspace):
    """Isolated verification of UFW preflight, 502/TLS/timeout classification, rollback and doctor/status."""

    def setUp(self):
        super().setUp()
        self.bin = self.path / "bin"
        self.bin.mkdir()
        for name, template in (("ufw", FAKE_UFW), ("journalctl", FAKE_JOURNALCTL)):
            exe = self.bin / name
            exe.write_text(template.format(python=sys.executable))
            exe.chmod(0o755)
        self.caddy = self.bin / "caddy"
        self.caddy.write_text("#!/bin/sh\nexit 0\n")
        self.caddy.chmod(0o755)
        self.stack.enter_context(patch.dict(host.SAFE, PATH=f"{self.bin}:/usr/bin:/bin"))
        self.stack.enter_context(patch.object(host, "plain_terminal", return_value=False))

        self.local_server = self.stack.enter_context(
            ThreadingHTTPServer(("127.0.0.1", 0), self._local_handler())
        )
        threading.Thread(target=self.local_server.serve_forever, daemon=True).start()
        self.stack.callback(self.local_server.shutdown)
        self.web_port = self.local_server.server_port

        self.setup_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.setup_listener.bind(("127.0.0.1", 0))
        self.setup_listener.listen(1)
        self.addCleanup(self.setup_listener.close)

        self.replace(host, ROOT=self.path)
        self.replace(
            access,
            SITE=self.path / "Caddyfile",
            UNIT=self.path / "fertile-https.service",
            BINARY=self.caddy,
            POLL_INTERVAL=0.05,
            PROGRESS_INTERVAL=0.1,
        )
        self.config = self.path / "config/runtime.env"
        self.config.parent.mkdir(mode=0o750)
        self.config.write_text(
            f"FERTILE_PROFILE=stable\nFERTILE_MARKET_SOURCE=replay\nWEB_PORT={self.web_port}\n"
        )
        self.config.chmod(0o600)
        self.replace(runtime, CONFIG=self.config)
        secrets = self.path / "secrets"
        secrets.mkdir(mode=0o700)
        (secrets / "production.enabled").write_bytes(b"production-v1\n")
        (secrets / "host-setup.enabled").write_bytes(b"primary-v1\n")

        self.proxy_mode = "healthy"
        self.cert, self.key = self.path / "proxy.crt", self.path / "proxy.key"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ed25519",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=dash.example.invalid",
                "-addext",
                "subjectAltName=DNS:dash.example.invalid,DNS:prior.example.invalid,IP:127.0.0.1",
                "-keyout",
                self.key,
                "-out",
                self.cert,
            ],
            check=True,
            capture_output=True,
        )
        self.proxy = self.stack.enter_context(
            ThreadingHTTPServer(("127.0.0.1", 0), self._proxy_handler())
        )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.cert, self.key)
        self.proxy.socket = ctx.wrap_socket(self.proxy.socket, server_side=True)
        threading.Thread(target=self.proxy.serve_forever, daemon=True).start()
        self.stack.callback(self.proxy.shutdown)
        self.proxy_port = self.proxy.server_port
        self.stack.enter_context(patch.dict(os.environ, SSL_CERT_FILE=str(self.cert)))

    @staticmethod
    def _local_handler():
        class LocalWeb(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(401 if self.path == "/manage/production/" else 200)
                self.end_headers()
                self.wfile.write(b'{"subject":"anonymous","products":[]}')

        return LocalWeb

    def _proxy_handler(self):
        owner = self

        class PublicProxy(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if owner.proxy_mode == "502":
                    self.send_response(502)
                    self.end_headers()
                    self.wfile.write(b"<html>502 Bad Gateway from edge proxy</html>")
                    return
                if owner.proxy_mode == "503":
                    self.send_response(503)
                    self.end_headers()
                    return
                if owner.proxy_mode == "wrong_app":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"unrelated":"parking-page"}')
                    return
                self.send_response(401 if self.path == "/manage/production/" else 200)
                self.end_headers()
                self.wfile.write(b'{"subject":"anonymous","products":[]}')

        return PublicProxy

    def set_ufw(self, stdout="", *, code=0, stderr=""):
        (self.bin / "ufw-stdout").write_text(stdout)
        (self.bin / "ufw-code").write_text(str(code))
        (self.bin / "ufw-stderr").write_text(stderr)

    def ufw_calls(self):
        path = self.bin / "ufw-calls"
        if not path.exists():
            return []
        return [json.loads(row) for row in path.read_text().splitlines() if row.strip()]

    def patch_managed_stack(self, *, https_state="active", dns_ip="192.0.0.9"):
        orig_connect = access.HTTPSConnection.connect
        proxy_port = self.proxy_port

        def connect_to_local_proxy(conn):
            conn.host = "127.0.0.1"
            conn.port = proxy_port
            return orig_connect(conn)

        def fake_getaddrinfo(name, port, *args, **kwargs):
            if name in ("dash.example.invalid", "prior.example.invalid"):
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (dns_ip, port))]
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        def atomic(path, data, mode=0o644):
            path.write_bytes(data)
            path.chmod(mode)

        def helper(action, value=""):
            self.assertEqual(action, "origin")
            runtime.set_origin(value)

        return (
            patch.object(host, "atomic", side_effect=atomic),
            patch.object(host, "helper", side_effect=helper),
            patch.object(trx, "systemctl"),
            patch.object(shutil, "which", side_effect=lambda cmd, path=None: str(self.bin / "ufw") if cmd == "ufw" else None),
            patch.object(socket, "getaddrinfo", side_effect=fake_getaddrinfo),
            patch.object(access, "_https_unit_state", return_value=https_state),
            patch.object(access.HTTPSConnection, "connect", connect_to_local_proxy),
            patch.object(
                access,
                "precheck",
                wraps=lambda name, active: (
                    access.require(
                        all(
                            access.ipaddress.ip_address(row[4][0]).is_global
                            for row in fake_getaddrinfo(name, 443)
                        ),
                        "请检查域名的公网 A/AAAA 解析",
                    ),
                    access.check_ufw(fake_getaddrinfo(name, 443)),
                ),
            ),
        )

    def run_cli_diagnostics(self, *argv, web_ready=200):
        args = cli.parser().parse_args(list(argv))
        systemd_json = json.dumps(
            {
                "manager": "systemd",
                "systemd": "active",
                "supervisor": "RUNNING",
                "supervisor_pid": 0,
                "services": {
                    "web": {
                        "enabled": True,
                        "state": "RUNNING",
                        "pid": 4242,
                        "live": 200,
                        "ready": web_ready,
                        "live_url": f"http://127.0.0.1:{self.web_port}/healthz/live",
                        "ready_url": f"http://127.0.0.1:{self.web_port}/healthz/ready",
                        "release": str(self.path / "releases" / REV),
                    }
                },
                "deployment": {"profile": "stable", "market_source": "replay", "release": REV},
            }
        )
        systemd_text = (
            "systemd fertile.target active\n"
            f"web                      RUNNING                  pid=4242 live=200 ready={web_ready}"
        )
        out = StringIO()
        with (
            patch.object(trx, "current", return_value=REV),
            patch.object(trx, "PENDING", self.path / "no-pending.json"),
            patch.object(cli.handoff, "journal", return_value=self.path / "no-handoff.json"),
            patch.object(trx, "verify"),
            patch.object(trx, "owned"),
            patch.object(trx, "check_running"),
            patch.object(trx, "validate_schema"),
            patch.object(trx, "ledger", return_value=[("20261228000000", "a" * 96)]),
            patch.object(trx, "read", return_value={"version": "v1.1.1", "manifest": {"build_mode": "release"}}),
            patch.object(
                host,
                "user",
                side_effect=lambda *cmd, **kw: systemd_json if "--json" in cmd else systemd_text,
            ),
            redirect_stdout(out),
        ):
            cli.diagnostics(args)
        return out.getvalue()

    def test_ufw_only_ssh_blocks_early_and_never_modifies_firewall_then_allow_retries_in_place(self):
        ssh_only = (
            "Status: active\n"
            "Logging: on (low)\n"
            "Default: deny (incoming), allow (outgoing), disabled (routed)\n"
            "New profiles: skip\n\n"
            "To                         Action      From\n"
            "--                         ------      ----\n"
            "22/tcp                     ALLOW IN    Anywhere\n"
            "22/tcp (v6)                ALLOW IN    Anywhere (v6)\n"
        )
        self.set_ufw(ssh_only)

        # Preflight during initial `install production --domain` warns immediately without aborting local setup.
        install_args = cli.parser().parse_args(
            ["install", "production", "--domain", "dash.example.invalid", "--version", "v1.1.1"]
        )
        install_args.setup = install_args.with_gateway = True
        install_args.entry = access.select(install_args, False)
        preflight_out = StringIO()
        # Isolate the simulated host from the test runner's init system.
        marker = self.path / "run/systemd/system"

        def host_path(*parts):
            path = Path(*parts)
            return marker if path == Path("/run/systemd/system") else path

        with (
            patch.object(cli, "Path", side_effect=host_path),
            patch.object(host, "check_os", return_value=("ubuntu", "24.04")),
            patch.object(host, "resources"),
            patch.object(trx, "current", return_value=REV),
            patch.object(host, "packages", return_value=[]),
            patch.object(host, "setup_packages", return_value=[]),
            patch.object(cli, "check_remote"),
            redirect_stdout(preflight_out),
        ):
            with self.assertRaisesRegex(ValueError, "systemd"):
                cli.preflight(install_args, "v1.1.1")
            marker.mkdir(parents=True)
            cli.preflight(install_args, "v1.1.1")
        self.assertIn("防火墙预检提醒", preflight_out.getvalue())
        self.assertIn("sudo ufw allow 80/tcp && sudo ufw allow 443/tcp", preflight_out.getvalue())

        with ExitStack() as stack:
            for ctx in self.patch_managed_stack(https_state="inactive"):
                stack.enter_context(ctx)

            # `--dry-run` / preview detects UFW blocking 80/443 upfront.
            with self.assertRaises(access.UfwBlockedError) as dry_err:
                access.preview(("https://dash.example.invalid", True))
            self.assertEqual(dry_err.exception.blocked_ports, (80, 443))
            self.assertIn("sudo ufw allow 80/tcp && sudo ufw allow 443/tcp", str(dry_err.exception))

            # Actual apply fails fast without waiting 180s, keeps local-only config & loopback listeners.
            started = time.monotonic()
            out = StringIO()
            with redirect_stdout(out), self.assertRaises(access.AccessPending) as pending:
                access.apply(("https://dash.example.invalid", True))
            self.assertLess(time.monotonic() - started, 2.0)
            msg = str(pending.exception)
            self.assertIn(f"本机服务：已就绪，http://127.0.0.1:{self.web_port} 通过检查", msg)
            self.assertIn("sudo ufw allow 80/tcp && sudo ufw allow 443/tcp", msg)
            self.assertIn("云厂商安全组", msg)
            self.assertIn("公网 DNS", msg)
            self.assertIn("未变更原有入口配置，当前生效访问方式：仅本机", msg)
            self.assertIn("sudo fertile access --domain dash.example.invalid", msg)
            self.assertFalse(access.SITE.exists())
            self.assertNotIn("WEB_PUBLIC_ORIGIN", runtime.read_settings(self.config))
            self.assertEqual(
                access.loopback_violations((self.web_port, self.setup_listener.getsockname()[1])),
                [],
            )

            # `doctor` and `status --json` clearly separate healthy local services from rolled-back public HTTPS.
            doctor_out = self.run_cli_diagnostics("doctor")
            self.assertIn("本机服务：健康", doctor_out)
            self.assertIn("仅回环监听", doctor_out)
            self.assertIn("公网 HTTPS：未启用（上次尝试 https://dash.example.invalid 失败已回滚 [ufw_blocked]", doctor_out)
            self.assertIn("sudo fertile access --domain dash.example.invalid", doctor_out)

            status_json = json.loads(self.run_cli_diagnostics("status", "--json"))
            self.assertTrue(status_json["local_access"]["healthy"])
            self.assertTrue(status_json["local_access"]["loopback_only"])
            self.assertEqual(status_json["public_access"]["state"], "rolled_back")
            self.assertEqual(
                status_json["public_access"]["last_failure"]["category"], "ufw_blocked"
            )

            # Partial allow (only 80/tcp allowed) pinpoints missing 443/tcp.
            self.set_ufw(ssh_only + "80/tcp                     ALLOW IN    Anywhere\n")
            partial = access.inspect_ufw()
            self.assertEqual(partial.state, "blocked")
            self.assertEqual(partial.blocked_ports, (443,))
            self.assertIn("sudo ufw allow 443/tcp", partial.zh)

            # Allowing 80/tcp & 443/tcp (including comment / app profile) and retrying in place succeeds!
            allowed_ufw = (
                ssh_only
                + "80/tcp                     ALLOW IN    Anywhere                   # acme\n"
                + "443/tcp                    ALLOW IN    Anywhere                   # https\n"
                + "80,443/tcp (Nginx Full (v6)) ALLOW IN  Anywhere (v6)\n"
            )
            self.set_ufw(allowed_ufw)

        with ExitStack() as stack:
            for ctx in self.patch_managed_stack(https_state="active"):
                stack.enter_context(ctx)
            retry_out = StringIO()
            with redirect_stdout(retry_out):
                access.apply(("https://dash.example.invalid", True))
            done_text = retry_out.getvalue()
            self.assertIn("UFW 预检通过", done_text)
            self.assertIn("访问入口已验证 https://dash.example.invalid", done_text)
            self.assertIn("首页 → 管理 → 生产机管理密钥", done_text)
            self.assertIn("数据链路与运维 → 接口设置 → 管理生产机 → 连接与凭据", done_text)
            self.assertEqual(
                runtime.read_settings(self.config)["WEB_PUBLIC_ORIGIN"],
                "https://dash.example.invalid",
            )
            caddy_cfg = access.SITE.read_text()
            self.assertIn("level WARN", caddy_cfg)
            self.assertNotIn("output discard", caddy_cfg)

            status_after = json.loads(self.run_cli_diagnostics("status", "--json"))
            self.assertEqual(status_after["public_access"]["state"], "ready")
            self.assertIsNone(status_after["public_access"]["last_failure"])
            self.assertTrue(status_after["public_access"]["probe"]["ok"])
            doctor_after = self.run_cli_diagnostics("doctor")
            self.assertIn("公网 HTTPS：已启用且正常（https://dash.example.invalid", doctor_after)

        # Firewall was NEVER modified: every single ufw invocation was read-only `status verbose`.
        calls = self.ufw_calls()
        self.assertTrue(calls)
        self.assertTrue(all(call == ["status", "verbose"] for call in calls), calls)

    def test_ufw_inactive_local_only_indeterminate_ipv6_and_cdn_dns(self):
        # 1) UFW inactive -> allowed without false alarm.
        self.set_ufw("Status: inactive\n")
        inactive = access.inspect_ufw()
        self.assertEqual(inactive.state, "inactive")
        self.assertIn("未启用", inactive.zh)

        # 2) Explicit `--local-only` works even if UFW blocks 80/443 and reports `local_only`.
        self.set_ufw(
            "Status: active\nDefault: reject (incoming), allow (outgoing)\n\n"
            "To                         Action      From\n"
            "--                         ------      ----\n"
            "OpenSSH                    ALLOW       Anywhere\n"
        )
        with ExitStack() as stack:
            for ctx in self.patch_managed_stack(https_state="not_installed"):
                stack.enter_context(ctx)
            local_out = StringIO()
            with redirect_stdout(local_out):
                access.apply(("", False))
            self.assertIn("访问入口已验证 仅本机", local_out.getvalue())
            status_local = json.loads(self.run_cli_diagnostics("status", "--json"))
            self.assertEqual(status_local["public_access"]["state"], "local_only")
            self.assertEqual(status_local["public_access"]["mode"], "local_only")
            text_status = self.run_cli_diagnostics("status")
            self.assertIn("本机服务：健康", text_status)
            self.assertIn("公网 HTTPS：未启用（仅本机模式", text_status)

        # 3) Permission denied, command failure, missing binary, or scoped/custom rules -> indeterminate (no false block).
        self.set_ufw("", code=1, stderr="ERROR: You need to be root to run this script\n")
        perm = access.inspect_ufw()
        self.assertEqual(perm.state, "indeterminate")
        self.assertEqual(perm.reason, "permission_denied")

        for rule_line in (
            "80,443/tcp                 ALLOW IN    203.0.113.0/24\n",
            "80,443/tcp on eth0         ALLOW IN    Anywhere\n",
            "CustomEdgeProfile          ALLOW IN    Anywhere\n",
        ):
            self.set_ufw(
                "Status: active\nDefault: deny (incoming), allow (outgoing)\n\n"
                "To                         Action      From\n"
                "--                         ------      ----\n" + rule_line
            )
            scoped = access.inspect_ufw()
            self.assertEqual(scoped.state, "indeterminate", rule_line)

        with patch.dict(host.SAFE, PATH=str(self.path / "empty-bin")):
            missing = access.inspect_ufw()
            self.assertEqual(missing.state, "indeterminate")
            self.assertEqual(missing.reason, "missing_command")

        # 4) IPv6 AAAA resolution when UFW manages v6 (has 22/tcp (v6)) but omits 80/443 (v6).
        self.set_ufw(
            "Status: active\nDefault: deny (incoming), allow (outgoing)\n\n"
            "To                         Action      From\n"
            "--                         ------      ----\n"
            "80,443/tcp                 ALLOW IN    Anywhere\n"
            "22/tcp (v6)                ALLOW IN    Anywhere (v6)\n"
        )
        aaaa = [
            (socket.AF_INET, 1, 6, "", ("192.0.0.9", 443)),
            (socket.AF_INET6, 1, 6, "", ("2606:4700:4700::1111", 443, 0, 0)),
        ]
        v6_missing = access.inspect_ufw(aaaa)
        self.assertEqual(v6_missing.state, "blocked")
        self.assertIn("IPv6", v6_missing.zh)

        # 5) Legitimate CDN / external proxy public IP (different from local interfaces) passes precheck.
        self.set_ufw(
            "Status: active\nDefault: deny (incoming), allow (outgoing)\n\n"
            "To                         Action      From\n"
            "--                         ------      ----\n"
            "WWW Full                   ALLOW IN    Anywhere\n"
            "WWW Full (v6)              ALLOW IN    Anywhere (v6)\n"
        )
        cdn_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]
        with (
            patch.object(socket, "getaddrinfo", return_value=cdn_addr),
            patch.object(socket, "socket"),
            redirect_stdout(StringIO()),
        ):
            access.precheck("cdn.example.invalid", False)

    def test_http_502_timeout_tls_classification_rollback_and_in_place_retry(self):
        self.set_ufw("Status: inactive\n")

        # Verify loopback guard catches any non-loopback listener on watched internal ports.
        wildcard = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        wildcard.bind(("0.0.0.0", 0))
        wildcard.listen(1)
        try:
            exposed_port = wildcard.getsockname()[1]
            self.assertTrue(access.loopback_violations((exposed_port,)))
            with self.assertRaisesRegex(ValueError, "回环地址"):
                access.verify_loopback_only((exposed_port,))
        finally:
            wildcard.close()

        # Seed a previously working managed origin using the legacy v1.1.1 Caddyfile format
        # to prove failed switches preserve existing configuration & accept legacy Caddyfiles.
        runtime.set_origin("https://prior.example.invalid")
        access.SITE.write_bytes(access.legacy_site("prior.example.invalid", self.web_port))
        access.UNIT.write_bytes(access.SERVICE)

        # Inject synthetic Caddy ACME/TLS error lines containing sensitive tokens to verify redaction.
        synthetic_secret = "SynthetiC_Admin_Key_Material_0123456789abcdef"
        env_key = "WEB_" + "ADMIN_TOKEN"
        (self.bin / "journal-stdout").write_text(
            'level=error msg="solving challenge: dial tcp 192.0.0.9:443: i/o timeout" '
            f"Authorization=Bearer {synthetic_secret} {env_key}={synthetic_secret} "
            "Cookie=session=topsecret https://user:pass@dash.example.invalid/hook?secret=abc "
            "ops@example.invalid\n"
        )

        # Case A: HTTP 502 from public proxy while local 127.0.0.1 Web is 200 and ports are open.
        self.proxy_mode = "502"

        with ExitStack() as stack:
            for ctx in self.patch_managed_stack(https_state="active", dns_ip="192.0.0.10"):
                stack.enter_context(ctx)
            # Bound the 180s wait in test via monotonic clock stepping after 2 real probes.
            real_sleep = time.sleep
            ticks = [0.0]

            def fast_monotonic():
                return 1000.0 + ticks[0]

            def fast_sleep(seconds):
                ticks[0] += max(seconds, 65.0)
                real_sleep(0.01)

            stack.enter_context(patch.object(access.time, "monotonic", side_effect=fast_monotonic))
            stack.enter_context(patch.object(access.time, "sleep", side_effect=fast_sleep))

            progress_out = StringIO()
            with redirect_stdout(progress_out), self.assertRaises(access.AccessPending) as err_502:
                access.apply(("https://dash.example.invalid", True))

            waited = progress_out.getvalue()
            self.assertIn("超时上限 180 秒", waited)
            self.assertIn("公网 HTTPS 验证等待中", waited)
            self.assertIn("HTTP 502", waited)

            diag_502 = str(err_502.exception)
            self.assertIn("http_502", diag_502)
            self.assertIn("https://dash.example.invalid/", diag_502)
            self.assertIn("HTTP 502", diag_502)
            self.assertIn("已回滚本次公网入口变更", diag_502)
            self.assertIn("保留原有公网入口 https://prior.example.invalid", diag_502)
            self.assertIn("192.0.0.10", diag_502)
            self.assertIn("对比本机与外部公共/权威 DNS", diag_502)
            self.assertIn("NS 切换缓存", diag_502)
            self.assertIn("Cloudflare Tunnel", diag_502)
            self.assertIn("合法 CDN", diag_502)
            self.assertIn("sudo fertile access --domain dash.example.invalid", diag_502)

            # Secrets in Caddy journal were completely redacted everywhere!
            saved_raw = access.status_file().read_text()
            for leaked in (synthetic_secret, "topsecret", "user:pass", "secret=abc", "ops@example.invalid"):
                self.assertNotIn(leaked, diag_502)
                self.assertNotIn(leaked, saved_raw)

            # Previous working origin and legacy Caddyfile were preserved by rollback!
            self.assertEqual(
                runtime.read_settings(self.config)["WEB_PUBLIC_ORIGIN"],
                "https://prior.example.invalid",
            )
            self.assertEqual(
                access.SITE.read_bytes(),
                access.legacy_site("prior.example.invalid", self.web_port),
            )
            self.assertEqual(access.loopback_violations((self.web_port,)), [])

            # If the currently active origin itself returns 502, `status --json` & `doctor` report degraded public HTTPS while local stays healthy!
            degraded = json.loads(self.run_cli_diagnostics("status", "--json"))
            self.assertTrue(degraded["local_access"]["healthy"])
            self.assertEqual(degraded["public_access"]["state"], "degraded")
            self.assertEqual(degraded["public_access"]["probe"]["category"], "http_502")
            self.assertEqual(degraded["public_access"]["probe"]["http_status"], 502)
            doctor_deg = self.run_cli_diagnostics("doctor")
            self.assertIn("本机服务：健康", doctor_deg)
            self.assertIn("公网 HTTPS：异常", doctor_deg)
            self.assertIn("http_502 / HTTP 502", doctor_deg)

            # Also verify plain-terminal ASCII rendering for doctor and status.
            with patch.object(host, "plain_terminal", return_value=True):
                ascii_doc = self.run_cli_diagnostics("doctor")
                self.assertTrue(ascii_doc.isascii())
                self.assertIn("Local services: healthy", ascii_doc)
                self.assertIn("Public HTTPS: degraded", ascii_doc)

            # Case B: Compare connection_timeout, connection_refused, tls_handshake, http_status (503) and capability_mismatch.
            self.proxy_mode = "503"
            with self.assertRaises(access.ProbeFailure) as err_503:
                access.check_browser("https://dash.example.invalid", self.web_port)
            self.assertEqual(err_503.exception.category, "http_status")
            self.assertEqual(err_503.exception.http_status, 503)

            self.proxy_mode = "wrong_app"
            with self.assertRaises(access.ProbeFailure) as err_cap:
                access.check_browser("https://dash.example.invalid", self.web_port)
            self.assertEqual(err_cap.exception.category, "capability_mismatch")
            self.assertEqual(err_cap.exception.path, "/api/v1/me/capabilities")

        # Connection refused against an unused loopback TCP port.
        unused = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        unused.bind(("127.0.0.1", 0))
        closed_port = unused.getsockname()[1]
        unused.close()
        with self.assertRaises(access.ProbeFailure) as err_refused:
            access.check_browser(f"https://127.0.0.1:{closed_port}", self.web_port)
        self.assertEqual(err_refused.exception.category, "connection_refused")

        # Connection timeout and TLS handshake EOF classification.
        with (
            patch.object(access.HTTPSConnection, "request", side_effect=TimeoutError("connect timed out")),
            self.assertRaises(access.ProbeFailure) as err_timeout,
        ):
            access.check_browser("https://dash.example.invalid", self.web_port)
        self.assertEqual(err_timeout.exception.category, "connection_timeout")

        with (
            patch.object(
                access.HTTPSConnection,
                "request",
                side_effect=ssl.SSLEOFError("EOF occurred in violation of protocol"),
            ),
            self.assertRaises(access.ProbeFailure) as err_tls,
        ):
            access.check_browser("https://dash.example.invalid", self.web_port)
        self.assertEqual(err_tls.exception.category, "tls_handshake")

        # Case C: Fix DNS / proxy upstream back to healthy 200/401 and retry in place -> succeeds!
        self.proxy_mode = "healthy"
        with ExitStack() as stack:
            for ctx in self.patch_managed_stack(https_state="active", dns_ip="192.0.0.9"):
                stack.enter_context(ctx)
            recovered_out = StringIO()
            with redirect_stdout(recovered_out):
                access.apply(("https://dash.example.invalid", True))
            self.assertEqual(
                runtime.read_settings(self.config)["WEB_PUBLIC_ORIGIN"],
                "https://dash.example.invalid",
            )
            self.assertEqual(
                access.SITE.read_bytes(), access.site("dash.example.invalid", self.web_port)
            )
            self.assertIn("首页 → 管理 → 生产机管理密钥", recovered_out.getvalue())
            self.assertIn(
                "数据链路与运维 → 接口设置 → 管理生产机 → 连接与凭据", recovered_out.getvalue()
            )
            healthy = json.loads(self.run_cli_diagnostics("status", "--json"))
            self.assertTrue(healthy["local_access"]["healthy"])
            self.assertEqual(healthy["public_access"]["state"], "ready")
            self.assertIsNone(healthy["public_access"]["last_failure"])


if __name__ == "__main__":
    unittest.main()
