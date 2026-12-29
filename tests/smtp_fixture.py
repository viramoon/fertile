"""A single, loopback-only submission with a disposable CA. No provider traffic."""

from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
import socket
import ssl
import subprocess
from unittest.mock import patch

import host_smtp


def _relay(listener, context, account):
    message = []
    raw, _ = listener.accept()
    raw.settimeout(4)
    with raw:
        if account["tls"] == "starttls":
            with raw.makefile("rwb", buffering=0) as file:
                file.write(b"220 local fixture\r\n")
                assert file.readline().startswith(b"EHLO ")
                file.write(b"250-test\r\n250 STARTTLS\r\n")
                assert file.readline() == b"STARTTLS\r\n"
                file.write(b"220 begin TLS\r\n")
        with (
            context.wrap_socket(raw, server_side=True) as tls,
            tls.makefile("rwb", buffering=0) as file,
        ):
            if account["tls"] == "implicit":
                file.write(b"220 local fixture\r\n")
            assert file.readline().startswith(b"EHLO ")
            file.write(b"250-test\r\n250 AUTH PLAIN\r\n")
            auth = file.readline().strip()
            if auth == b"AUTH PLAIN":
                file.write(b"334 \r\n")
                auth = file.readline().strip()
            token = b"\0" + account["username"].encode() + b"\0" + account["password"].encode()
            assert auth.removeprefix(b"AUTH PLAIN ") == b64encode(token)
            file.write(b"235 authenticated\r\n")
            assert file.readline().strip() == b"MAIL FROM:<" + account["from"].encode() + b">"
            file.write(b"250 ok\r\n")
            assert file.readline().strip() == b"RCPT TO:<" + account["to"].encode() + b">"
            file.write(b"250 ok\r\n")
            assert file.readline() == b"DATA\r\n"
            file.write(b"354 ready\r\n")
            while (line := file.readline()) != b".\r\n":
                assert line
                message.append(line)
            file.write(b"250 accepted\r\n")
            assert file.readline() == b"QUIT\r\n"
            file.write(b"221 bye\r\n")
    return b"".join(message)


def send_local(root, account):
    cert, key = root / "fixture.crt", root / "fixture.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-new",
            "-x509",
            "-nodes",
            "-days",
            "1",
            "-newkey",
            "rsa:2048",
            "-keyout",
            key,
            "-out",
            cert,
            "-subj",
            "/CN=smtp.example.test",
            "-addext",
            "subjectAltName=DNS:smtp.example.test",
        ],
        check=True,
        capture_output=True,
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, key)
    real_run = subprocess.run
    with socket.socket() as listener, ThreadPoolExecutor(1) as pool:
        listener.bind(("127.0.0.1", 0))
        listener.settimeout(5)
        listener.listen()
        local = listener.getsockname()[1]

        def transport(command, **options):
            assert command[:2] == ["/usr/bin/curl", "--disable"]
            assert options["env"] == {}
            assert not any(
                value in str(command)
                for value in (account["username"], account["password"], account["to"])
            )
            # Keep certificate and hostname checks. Replace only the transport endpoint and CA.
            return real_run(
                [*command, "--connect-to", f"::127.0.0.1:{local}", "--cacert", cert], **options
            )

        pending = pool.submit(_relay, listener, server, account)
        with (
            patch("host_smtp.socket.getaddrinfo", return_value=[(0, 0, 0, "", ("1.1.1.1", 465))]),
            patch("host_smtp.subprocess.run", side_effect=transport),
        ):
            result = host_smtp.send_test(account)
        return result, pending.result(timeout=6)
