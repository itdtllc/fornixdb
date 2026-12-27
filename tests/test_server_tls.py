"""The server's own TLS path (`serve --tls-cert/--tls-key`): a real handshake
with a private certificate, clients that trust it only through --ca-file, and
a stalled handshake that must not hold up anyone else."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb.adapters import mcp_http
from fornixdb.adapters.mcp_http import Hub, make_server
from fornixdb.auth import AuthStore
from fornixdb.core import MemoryStore
from fornixdb.push import push
from fornixdb.remote import RemoteClient, RemoteError

PW = "correct horse battery staple 42"
ADMIN = "memory.read memory.write owner-admin"


def _self_signed(d: Path):
    cert, key = d / "cert.pem", d / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=localhost", "-addext",
         "subjectAltName=DNS:localhost,IP:127.0.0.1",
         "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True)
    return str(cert), str(key)


@unittest.skipUnless(shutil.which("openssl"), "needs the openssl command")
class TestBuiltInTLS(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        try:
            self.cert, self.key = _self_signed(d)
        except subprocess.CalledProcessError as e:     # e.g. LibreSSL without -addext
            self.skipTest(f"openssl could not make a test cert: {e.stderr[:200]!r}")
        self.db = str(d / "fornix.db")
        MemoryStore(db_path=self.db).close()
        self.auth = AuthStore(d / "auth.db")
        self.auth.init_owner(PW, "https://127.0.0.1:0")
        self.hub = Hub(self.db, self.auth, shared=False)
        self.srv = make_server(self.hub, "127.0.0.1", 0,
                               tls_cert=self.cert, tls_key=self.key)
        port = self.srv.server_address[1]
        self.base = f"https://127.0.0.1:{port}"
        self.auth.set("public_url", self.base)
        self.hub.allowed_origins = {self.base}
        threading.Thread(target=self.srv.serve_forever, args=(0.02,),
                         daemon=True).start()
        _, self.tok = self.auth.create_static("laptop", ADMIN)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.hub.close()
        self.auth.close()
        self.tmp.cleanup()

    def test_remote_client_with_ca_file(self):
        cli = RemoteClient(self.base, self.tok, ca_file=self.cert)
        out = cli.hook("/hook/ping", {})
        self.assertIsInstance(out, dict)

    def test_untrusted_certificate_refused(self):
        cli = RemoteClient(self.base, self.tok)          # system CAs only
        with self.assertRaises(RemoteError):
            cli.hook("/hook/ping", {})

    def test_plain_http_to_tls_port_gets_nothing_useful(self):
        port = self.srv.server_address[1]
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            try:
                s.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
                s.settimeout(5)
                data = s.recv(4096)
            except (ConnectionError, socket.timeout):   # reset/abort = closed
                data = b""
        self.assertNotIn(b"200 OK", data)

    def test_push_over_tls(self):
        d = Path(self.tmp.name) / "local"
        d.mkdir()
        local = MemoryStore(db_path=str(d / "laptop.db"))
        try:
            for i in range(5):
                local.store(f"tls fact {i}", "detail", project="Widgets")
            out = push(local.conn, self.base, self.tok, work_dir=d,
                       sleep=lambda _s: None, ca_file=self.cert)
            self.assertEqual(out["counts"]["inserted"], 5)
        finally:
            local.close()

    def test_stalled_handshake_does_not_block_others(self):
        """A client that connects and never speaks TLS must not hold the
        accept loop: other clients are still served promptly."""
        port = self.srv.server_address[1]
        stalls = [socket.create_connection(("127.0.0.1", port)) for _ in range(3)]
        try:
            time.sleep(0.2)
            cli = RemoteClient(self.base, self.tok, ca_file=self.cert)
            t0 = time.monotonic()
            cli.hook("/hook/ping", {}, timeout=5)
            self.assertLess(time.monotonic() - t0, 3)
        finally:
            for s in stalls:
                s.close()


class TestConnectionCap(unittest.TestCase):
    """Idle sockets cannot use up threads without bound: past the cap a new
    connection is closed at once, and a freed slot serves the next client."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.db = str(d / "fornix.db")
        MemoryStore(db_path=self.db).close()
        self.auth = AuthStore(d / "auth.db")
        self.auth.init_owner(PW, "http://127.0.0.1:0")
        self._cap = mcp_http.MAX_CONNECTIONS
        mcp_http.MAX_CONNECTIONS = 2
        self.hub = Hub(self.db, self.auth, shared=False)
        self.srv = make_server(self.hub, "127.0.0.1", 0)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, args=(0.02,),
                         daemon=True).start()

    def tearDown(self):
        mcp_http.MAX_CONNECTIONS = self._cap
        self.srv.shutdown()
        self.srv.server_close()
        self.hub.close()
        self.auth.close()
        self.tmp.cleanup()

    def _get_health(self):
        # A connection the server closes on arrival can surface as an empty
        # read, a reset, or (Windows, WinError 10053) an abort, from recv or
        # already from sendall: all of them mean "closed", not a test error.
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            try:
                s.sendall(b"GET /healthz HTTP/1.0\r\nHost: x\r\n\r\n")
                s.settimeout(5)
                return s.recv(4096)
            except (ConnectionError, socket.timeout):
                return b""

    def test_over_cap_is_closed_then_slot_frees(self):
        idle = [socket.create_connection(("127.0.0.1", self.port)) for _ in range(2)]
        time.sleep(0.2)
        self.assertNotIn(b" 200 ", self._get_health())
        for s in idle:
            s.close()
        time.sleep(0.3)
        self.assertIn(b" 200 ", self._get_health())


if __name__ == "__main__":
    unittest.main()
