"""Bounded HTTP probes and webhook delivery. Responses are small and fully buffered."""

from email.message import Message
from functools import partial
from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import time
from typing import cast
from urllib.error import HTTPError
from urllib.request import (
    AbstractHTTPHandler,
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener as urllib_opener,
)

MAX_RESPONSE = 256 * 1024
MAX_ACCOUNT_RESPONSE = 12 * 1024 * 1024  # 24 views of <=480,000 bytes plus envelope
WORKER = Path(__file__).resolve()


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("HTTP deadline exceeded")
    return seconds


def read_response(response, limit=MAX_RESPONSE):
    if not 200 <= response.status < 300:
        return response.status, b""
    length = getattr(response, "length", None)
    if length is not None and length > limit:
        raise ValueError("oversized HTTP response")
    body = response.read(limit + 1)
    # read(size) may return a valid-looking prefix on premature EOF.
    if len(body) > limit or getattr(response, "length", None):
        raise ValueError("oversized or incomplete HTTP response")
    return response.status, body


class LoopbackSocket(socket.socket):
    """Use the original deadline for every buffered header and body read."""

    def __init__(self, deadline):
        super().__init__(socket.AF_INET, socket.SOCK_STREAM)
        self.deadline = deadline

    def recv_into(self, buffer, nbytes=0, flags=0):
        self.settimeout(remaining(self.deadline))
        return super().recv_into(buffer, nbytes, flags)


class LoopbackConnection(HTTPConnection):
    def __init__(self, host, *, deadline, timeout):
        super().__init__(host, timeout=timeout)
        self.deadline = deadline

    def connect(self):
        if not 0 < self.port <= 65535:
            raise ValueError("invalid probe port")
        self.sock = LoopbackSocket(self.deadline)
        self.sock.settimeout(remaining(self.deadline))
        self.sock.connect(("127.0.0.1", self.port))
        self.sock.settimeout(remaining(self.deadline))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def worker():
    # A resolver or TLS handshake can block outside a Python socket read.
    # The caller can kill and reap this process. Bound it even if the caller dies.
    deadline, local, url, method, headers = json.loads(sys.stdin.buffer.readline())
    signal.setitimer(signal.ITIMER_REAL, remaining(deadline))
    data = sys.stdin.buffer.read() if method == "POST" else None
    request = Request(url, data=data, method=method, headers=headers)
    opener = urllib_opener(ProxyHandler({}), NoRedirect()) if local else urllib_opener(NoRedirect())
    try:
        with opener.open(request, timeout=remaining(deadline)) as response:
            status, body = read_response(response)
    except HTTPError as error:
        with error:
            status, body = error.code, b""
    sys.stdout.buffer.write(str(status).encode() + b"\n" + body)


def isolated_request(deadline, local, url, method, headers, body):
    # Keep the URL, headers and notification out of command lines and logs.
    metadata = [deadline, local, url, method, headers]
    data = json.dumps(metadata).encode() + b"\n" + (body or b"")
    remaining(deadline)
    with subprocess.Popen(
        [sys.executable, "-I", "-S", "-B", WORKER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as child:
        try:
            output, _ = child.communicate(input=data, timeout=remaining(deadline))
        except subprocess.TimeoutExpired:
            raise TimeoutError("HTTP deadline exceeded") from None
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
    code, separator, body = output.partition(b"\n")
    if child.returncode or not separator or not re.fullmatch(rb"[1-5][0-9]{2}", code):
        raise OSError("HTTP request failed")
    return int(code), body


class Response(BytesIO):
    reason = ""

    def __init__(self, status, body):
        super().__init__(body)
        self.status = status


class IsolatedConnection:
    """The HTTPConnection interface used by urllib, with all I/O in a worker."""

    sock = None

    def __init__(self, host, *, deadline, timeout, local, url):
        self.deadline = deadline
        self.local = local
        self.url = url
        self.response = None

    def set_debuglevel(self, level):
        pass  # Never log private request arguments.

    def request(self, method, selector, body, headers, *, encode_chunked):
        self.response = Response(
            *isolated_request(self.deadline, self.local, self.url, method, headers, body)
        )

    def getresponse(self):
        return self.response

    def close(self):
        if self.response is not None:
            self.response.close()


class DeadlineOpener(AbstractHTTPHandler):
    def __init__(self, local):
        super().__init__()
        self.local = local

    def open(self, request, *, timeout):
        deadline = time.monotonic() + timeout
        if not request.host or request.type not in {"http", "https"}:
            raise ValueError("expected HTTP or HTTPS")
        limit = MAX_RESPONSE
        if (
            self.local
            and request.type == "http"
            and request.get_method() == "GET"
            and re.fullmatch(r"127\.0\.0\.1(?::[0-9]+)?", request.host)
        ):
            # The service manifest uses literal loopback addresses. No DNS,
            # proxies, redirects or extra processes on this high-frequency path.
            if request.selector == "/api/v1/accounts":
                limit = MAX_ACCOUNT_RESPONSE
            connection = partial(LoopbackConnection, deadline=deadline)
        else:
            connection = partial(
                IsolatedConnection, deadline=deadline, local=self.local, url=request.full_url
            )
        request.timeout = remaining(deadline)
        # do_open uses only the host/timeout constructor and a single exchange.
        # Its type stub also requires unrelated HTTPConnection constructor options.
        with self.do_open(cast(type[HTTPConnection], connection), request) as response:
            status, body = read_response(response, limit)
        remaining(deadline)
        if not 200 <= status < 300:
            raise HTTPError("", status, "HTTP request failed", Message(), BytesIO())
        return Response(status, body)


def build_opener(*, local=False):
    return DeadlineOpener(local)


if __name__ == "__main__":
    worker()
