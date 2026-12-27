"""Wrong input to the hosted server: always an answer that is no 500, the next
request works, and no path of the server's disk is told to a client."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import json
import unittest
import urllib.error
import urllib.request

from fornixdb import errlog
from fornixdb.adapters.mcp_server import TOOLS
from test_mcp_http import ServerCase as _ServerCase

SENSES = {"look", "see", "feel", "recaption"}       # never run by a sweep
ODD = [None, 7, 1.5, True, "x", "", [], ["x"], {}, {"x": 1}]


class TestWrongInput(_ServerCase):
    limits = {"mcp": (100000, 100000)}          # the limiter is not what's tested

    def setUp(self):
        super().setUp()
        self.token = self.login()[1]["access_token"]

    def _post(self, body: bytes, **headers):
        req = urllib.request.Request(self.base + "/mcp", data=body, method="POST", headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
            **headers})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def _fine(self, body, **headers):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        with self.subTest(body=raw[:160], headers=headers):
            st, said = self._post(raw, **headers)
            self.assertLess(st, 500, said[:300])
            self.assertNotIn(self.tmp.name.encode(), said)
            if said:
                json.loads(said)

    def test_odd_messages(self):
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
        for n in (900, 3000, 20_000):
            self._fine(b'{"id":1,"method":"tools/call","params":{"name":"remember",'
                       b'"arguments":{"title":"x","content":' + b"[" * n + b"]" * n + b"}}}")
        for raw in (b"", b"hello", b'{"a":"\xff\xfe"}', b"[" * 100_000, b"[]", b"7", b"null",
                    b'{"id":' + b"9" * 6000 + b',"method":"ping"}'):
            self._fine(raw)
        for v in ODD:
            self._fine({"jsonrpc": "2.0", "id": 1, "method": v})
            self._fine({"jsonrpc": "2.0", "id": v, "method": "ping"})
            for method in ("initialize", "tools/list", "ping", "server/discover"):
                self._fine({"jsonrpc": "2.0", "id": 1, "method": method, "params": v})
                self._fine({"jsonrpc": "2.0", "id": 1, "method": method, "params": {"_meta": v}})
            self._fine({**call, "params": v})
            self._fine({**call, "params": {"name": v, "arguments": {}}})
            self._fine({**call, "params": {"name": "recall_memory", "arguments": v}})
            self._fine({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": v, "clientInfo": v, "capabilities": v}})
            meta = {"io.modelcontextprotocol/protocolVersion": v,
                    "io.modelcontextprotocol/clientInfo": v}
            self._fine({**call, "params": {"name": "recall_memory", "_meta": meta,
                                           "arguments": {"query": "x"}}})
            meta["io.modelcontextprotocol/protocolVersion"] = "2026-07-28"
            self._fine({**call, "params": {"name": v, "_meta": meta, "arguments": v}},
                       **{"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call",
                          "Mcp-Name": "recall_memory"})
        self.assertEqual(self._post(b'{"jsonrpc":"2.0","id":1,"method":"ping"}')[0], 200)
        self.assertEqual(errlog.recent(errlog.path_for(self.db)), [])

    def test_odd_arguments(self):
        names = [t for t in TOOLS if t["name"] not in SENSES]
        names.append({"name": "introduce", "inputSchema": {"properties": {
            "code": {}}}})
        for t in names:
            props = t["inputSchema"]["properties"]
            for arg in (*props, "pass"):
                for v in (None, 7, True, ["x"], {"x": 1}, "a\ud800"):
                    args = {r: "x" for r in t["inputSchema"].get("required", ())}
                    self._fine({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                        "name": t["name"], "arguments": {**args, arg: v}}})
        self.assertEqual(self._post(b'{"jsonrpc":"2.0","id":1,"method":"ping"}')[0], 200)


if __name__ == "__main__":
    unittest.main()
