"""Real private Unix sockets, with no process management outside the fixture."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
import os
from pathlib import Path
import socket
from socketserver import UnixStreamServer
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import Mock, patch
from xmlrpc.client import Fault, dumps, loads

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import supervision as ctl


class ControlSocket(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.sock = self.root / "supervisor.sock"
        self.calls = []
        for name, value in (
            ("RUN", self.root),
            ("CONF", self.root / "supervisord.conf"),
            ("SNAPSHOT", self.root / "services.json"),
        ):
            change = patch.object(ctl, name, value)
            change.start()
            self.addCleanup(change.stop)

    @contextmanager
    def server(self, reply, *, trickle=False):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(handler):
                params, method = loads(handler.rfile.read(int(handler.headers["Content-Length"])))
                self.calls.append((method, params))
                answer = reply(method, params)
                if answer is None:  # The server accepted the request but dropped its reply.
                    return
                if isinstance(answer, Fault):
                    body = dumps(answer).encode()
                elif isinstance(answer, bytes):
                    body = answer
                else:
                    body = dumps((answer,), methodresponse=True).encode()
                try:
                    handler.send_response(200)
                    handler.send_header("Content-Type", "text/xml")
                    handler.send_header("Content-Length", str(len(body)))
                    handler.end_headers()
                    if trickle:
                        for offset in range(0, len(body), 8):
                            handler.wfile.write(body[offset : offset + 8])
                            time.sleep(0.04)
                    else:
                        handler.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(handler, *args):
                pass

        with UnixStreamServer(str(self.sock), Handler) as server:
            thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            try:
                yield
            finally:
                server.shutdown()
                thread.join(2)
                self.sock.unlink()

    def test_missing_or_stale_socket_permits_start(self):
        self.assertEqual(ctl.daemon_pid(), 0)
        with socket.socket(socket.AF_UNIX) as dead:
            dead.bind(str(self.sock))
        self.assertEqual(ctl.daemon_pid(), 0)

    def test_running_daemon_without_socket_is_not_absent(self):
        # The selected pidfile and exact config identify this controlled child.
        with subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import time; time.sleep(10)",
                "supervisord",
                "-c",
                str(ctl.CONF),
            ]
        ) as process:
            try:
                (self.root / "supervisord.pid").write_text(str(process.pid))
                with self.assertRaises(RuntimeError):
                    ctl.daemon_pid()
            finally:
                process.terminate()
        self.assertEqual(ctl.daemon_pid(), 0)

    def test_uncertain_status_cannot_start_a_second_daemon_or_report_shutdown(self):
        for error in (
            PermissionError(),
            ConnectionResetError(),
            TimeoutError(),
            Fault(6, "shutting down"),
        ):
            api = Mock()
            api.getPID.side_effect = error
            with (
                self.subTest(error=error),
                patch.object(ctl, "connection", return_value=api),
                patch.object(ctl.subprocess, "run") as launch,
                patch.object(ctl, "wait_daemon"),
            ):
                with self.assertRaises((OSError, RuntimeError, Fault)):
                    ctl.start_daemon()
                launch.assert_not_called()
                with self.assertRaises((OSError, RuntimeError, Fault)):
                    ctl.down()

    def test_read_deadline_does_not_change_global_socket_timeout(self):
        def stalled(*_):
            time.sleep(0.7)
            return 77

        default = socket.getdefaulttimeout()
        with self.server(stalled), patch.object(ctl, "RPC_TIMEOUT", 0.08, create=True):
            start = time.monotonic()
            with self.assertRaises((TimeoutError, RuntimeError)):
                ctl.daemon_pid()
            self.assertLess(time.monotonic() - start, 0.5)
        self.assertEqual(socket.getdefaulttimeout(), default)
        self.assertEqual(self.calls, [("supervisor.getPID", ())])

    def test_streaming_partial_reply_cannot_reset_the_original_deadline(self):
        with self.server(lambda *_: 77, trickle=True), patch.object(ctl, "RPC_TIMEOUT", 0.15):
            start = time.monotonic()
            with self.assertRaisesRegex(TimeoutError, "getPID"):
                ctl.daemon_pid()
            self.assertLess(time.monotonic() - start, 0.5)

    def test_shutdown_checks_for_manager_replacement_and_confirms_exit(self):
        pid = os.getpid()
        api = Mock()
        api.getAllProcessInfo.return_value = []
        with (
            patch.object(ctl, "connection", return_value=api),
            patch.object(ctl, "daemon_pid", return_value=pid),
            patch.object(ctl.select, "poll") as poll,
        ):
            api.getPID.return_value = pid + 1
            with self.assertRaisesRegex(RuntimeError, "identity changed"):
                ctl.down()
            api.shutdown.assert_not_called()
            api.getPID.return_value = pid
            poll.return_value.poll.return_value = []
            with self.assertRaisesRegex(RuntimeError, "shutdown timed out"):
                ctl.down()
            poll.return_value.poll.assert_called_once_with(35_000)
            api.shutdown.assert_called_once_with()
            poll.return_value.poll.return_value = [(1, ctl.select.POLLIN)]
            with self.assertRaisesRegex(RuntimeError, "another supervisord"):
                ctl.down()

    def test_stop_wait_budget_exceeds_query_budget(self):
        def stopping(*_):
            time.sleep(0.12)
            return True

        with self.server(stopping), patch.object(ctl, "RPC_TIMEOUT", 0.03, create=True):
            self.assertTrue(ctl.connection().stopProcess("web", True))
        self.assertEqual(self.calls, [("supervisor.stopProcess", ("web", True))])

    def test_lost_action_reply_is_not_retried(self):
        with self.server(lambda *_: None):
            with self.assertRaises((OSError, RuntimeError)):
                ctl.connection().startProcess("web", True)
        self.assertEqual(self.calls, [("supervisor.startProcess", ("web", True))])

    def test_invalid_daemon_identity_and_malformed_reply_are_not_downtime(self):
        for answer in (True, 0, -1, "100", {}, b"not xml"):
            with self.subTest(answer=answer), self.server(lambda *_: answer):
                with self.assertRaises(RuntimeError):
                    ctl.daemon_pid()

    def test_invalid_process_list_and_reload_never_authorize_mutation(self):
        row = dict(name="web", group="web", statename="RUNNING", state=20, pid=12, exitstatus=0)
        for method, args, reply in [
            ("getProcessInfo", ("web",), dict(row, name="other")),
            ("getProcessInfo", ("web",), dict(row, pid=True)),
            ("getProcessInfo", ("web",), dict(row, pid=0)),
            ("getProcessInfo", ("web",), dict(row, state=0)),
            ("getProcessInfo", ("web",), dict(row, statename="UNKNOWN", state=1000)),
            ("getAllProcessInfo", (), [row, row]),
            ("getAllProcessInfo", (), [dict(row, statename="")]),
            ("getAllProcessInfo", (), {}),
            ("reloadConfig", (), [[[], ["web"], 1]]),
            ("reloadConfig", (), []),
            ("reloadConfig", (), [[["web"], [], ["web"]]]),
            ("addProcessGroup", ("web",), False),
            ("shutdown", (), 1),
        ]:
            with self.subTest(method=method, reply=reply), self.server(lambda *_: reply):
                with self.assertRaises(RuntimeError):
                    getattr(ctl.connection(), method)(*args)

    def test_valid_pid_process_and_changes_round_trip(self):
        row = dict(name="web", group="web", statename="RUNNING", state=20, pid=12, exitstatus=0)
        replies = iter([12, row, [row], [[["web"], ["worker"], []]], True])
        with self.server(lambda *_: next(replies)):
            api = ctl.connection()
            self.assertEqual(api.getPID(), 12)
            self.assertEqual(api.getProcessInfo("web")["pid"], 12)
            self.assertEqual(api.getAllProcessInfo()[0]["statename"], "RUNNING")
            self.assertEqual(api.reloadConfig(), [[["web"], ["worker"], []]])
            self.assertTrue(api.removeProcessGroup("worker"))

    def test_preserves_process_faults_for_recovery(self):
        with self.server(lambda *_: Fault(10, "BAD_NAME")):
            with self.assertRaises(Fault) as failure:
                ctl.connection().getProcessInfo("web")
        self.assertEqual(failure.exception.faultCode, 10)


if __name__ == "__main__":
    unittest.main()
