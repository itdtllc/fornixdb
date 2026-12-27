"""Security-review regressions for the hosted server (2026-12-10): request
framing, idle connections, single-use codes and refresh tokens under races,
and clients that never carry a token through a redirect."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import json
import os
import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb.adapters import mcp_http
from fornixdb.auth import AuthError

from test_mcp_http import ServerCase


def raw(port, data: bytes, wait=0.5) -> bytes:
    s = socket.create_connection(("127.0.0.1", port))
    out = b""
    try:
        s.sendall(data)
        time.sleep(wait)
        s.settimeout(1)
        while True:
            c = s.recv(65536)
            if not c:
                break
            out += c
    except (socket.timeout, ConnectionError):   # Windows: a close can arrive
        pass                                     # as a reset/abort (10053/10054)
    s.close()
    return out


class TestFraming(ServerCase):
    def port(self):
        return self.srv.server_address[1]

    def test_unread_body_is_never_a_second_request(self):
        inner = b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n"
        out = raw(self.port(), b"POST /mcp HTTP/1.1\r\nHost: x\r\nContent-Type: "
                  b"application/json\r\nContent-Length: %d\r\n\r\n" % len(inner) + inner)
        self.assertEqual(out.count(b"HTTP/1.1 "), 1)       # only the 401
        self.assertIn(b" 401 ", out.split(b"\r\n")[0])

    def test_chunked_bodies_refused_and_connection_closed(self):
        out = raw(self.port(), b"POST /mcp HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: "
                  b"chunked\r\n\r\n1a\r\nGET /healthz HTTP/1.1\r\n\r\n\r\n0\r\n\r\n")
        self.assertIn(b" 411 ", out.split(b"\r\n")[0])
        self.assertEqual(out.count(b"HTTP/1.1 "), 1)

    def test_keepalive_still_works_for_well_formed_requests(self):
        one = b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n"
        out = raw(self.port(), one + one)
        self.assertEqual(out.count(b"HTTP/1.1 200"), 2)

    def test_idle_connection_is_dropped(self):
        old = self.srv.RequestHandlerClass.timeout
        self.srv.RequestHandlerClass.timeout = 1
        try:
            s = socket.create_connection(("127.0.0.1", self.port()))
            s.settimeout(5)
            t0 = time.time()
            try:
                got = s.recv(10)
            except ConnectionError:       # Windows: the drop as a reset/abort
                got = b""
            self.assertEqual(got, b"")
            self.assertLess(time.time() - t0, 4)
            s.close()
        finally:
            self.srv.RequestHandlerClass.timeout = old


class TestSingleUseUnderRaces(ServerCase):
    def _race(self, fn, n=8):
        results, barrier = [], threading.Barrier(n)

        def go():
            barrier.wait()
            try:
                results.append(("ok", fn()))
            except AuthError as e:
                results.append(("err", e.code))
        ts = [threading.Thread(target=go) for _ in range(n)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        return results

    def test_a_code_exchanged_concurrently_yields_one_grant_at_most(self):
        _, reg = self.register()
        v, c = self.pkce()
        st, h, _ = self.authorize(reg["client_id"], c)
        from urllib.parse import parse_qs, urlsplit
        code = parse_qs(urlsplit(h["Location"]).query)["code"][0]
        form = {"code": code, "client_id": reg["client_id"],
                "redirect_uri": "http://127.0.0.1:33418/callback", "code_verifier": v}
        for _ in range(40):     # the window is microseconds wide: race it often
            with self.auth.conn:
                self.auth.conn.execute("UPDATE code SET used = NULL")
            res = self._race(lambda: self.auth.exchange_code(dict(form)))
            self._one_winner_and_it_is_revoked(res)

    def _one_winner_and_it_is_revoked(self, res):
        wins = [r for r in res if r[0] == "ok"]
        self.assertLessEqual(len(wins), 1)
        for _, tok in wins:     # a raced replay revokes what the winner got
            with self.assertRaises(AuthError):
                self.auth.authenticate(tok["access_token"])

    def test_a_refresh_token_used_concurrently_rotates_once_at_most(self):
        _, toks = self.login()
        for _ in range(40):
            with self.auth.conn:
                self.auth.conn.execute("UPDATE token SET used = NULL, revoked = NULL "
                                       "WHERE kind = 'refresh'")
            res = self._race(lambda: self.auth.refresh(
                {"refresh_token": toks["refresh_token"]}))
            self._one_winner_and_it_is_revoked(res)


class _Redirector(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        _Redirector.seen.append((self.path, self.headers.get("Authorization")))
        self.send_response(302)
        self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/stolen")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST


class TestClientsDontFollowRedirects(unittest.TestCase):
    def setUp(self):
        _Redirector.seen = []
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Redirector)
        threading.Thread(target=self.srv.serve_forever, args=(0.02,),
                         daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def test_remote_hook(self):
        from fornixdb.remote import RemoteClient, RemoteError
        with self.assertRaisesRegex(RemoteError, "302"):
            RemoteClient(self.url, "fdb_secret").hook("/hook/ping", {})
        self.assertEqual([p for p, _ in _Redirector.seen], ["/hook/ping"])

    def test_push_client(self):
        from fornixdb.push import _Client
        st, _ = _Client(self.url, "fdb_secret", sleep=lambda s: None).call(
            "/admin/import/start", b"{}", "application/json")
        self.assertEqual(st, 302)
        self.assertNotIn("/stolen", [p for p, _ in _Redirector.seen])


class TestConsentWording(ServerCase):
    def test_owner_admin_says_it_can_import_stores(self):
        body = mcp_http._consent_body({"display_name": None, "client_name": "x"},
                                      {"redirect_uri": "http://127.0.0.1:1/cb"},
                                      "memory.read owner-admin")
        self.assertIn("IMPORT WHOLE STORES", body)


class TestRateLimiterIsBounded(unittest.TestCase):
    def test_idle_full_buckets_are_dropped(self):
        rl = mcp_http.RateLimiter({"unauth": (1000.0, 2)})
        rl.MAX_KEYS = 100
        for i in range(500):
            rl.take("unauth", f"10.0.{i // 250}.{i % 250}")
        time.sleep(0.01)
        rl.take("unauth", "1.2.3.4")
        self.assertLess(len(rl._b), 150)


if __name__ == "__main__":
    unittest.main()
