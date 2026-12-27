"""The hosted server speaks MCP revision 2026-07-28 (no handshake, no
session; version in a header and in the body) beside the older way."""
import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import base64
import json
import time

from test_mcp_http import ServerCase, call

V = "2026-07-28"
P = "io.modelcontextprotocol/"


def meta(version=V, caps=True, app="probe"):
    m = {P + "protocolVersion": version,
         P + "clientInfo": {"name": app, "version": "9"}}
    if caps:
        m[P + "clientCapabilities"] = {}
    return m


class TestModern(ServerCase):
    def setUp(self):
        super().setUp()
        _, self.tok = self.auth.create_static("Desk")

    def post(self, method, params=None, headers=None, m=None, mid=1, drop=()):
        params = dict(params or {})
        if m is not False:
            params["_meta"] = m or meta()
        h = {"Authorization": f"Bearer {self.tok}", "MCP-Protocol-Version": V,
             "Mcp-Method": method}
        if method == "tools/call":
            h["Mcp-Name"] = params.get("name", "")
        h.update(headers or {})
        for k in drop:
            h.pop(k, None)
        st, hd, b = call("POST", self.base + "/mcp",
                         {"jsonrpc": "2.0", "id": mid, "method": method, "params": params}, h)
        return st, hd, (json.loads(b) if b else None)

    def test_discover_list_and_call_without_a_handshake(self):
        st, hd, r = self.post("server/discover")
        self.assertEqual(st, 200)
        self.assertNotIn("Mcp-Session-Id", hd)
        r = r["result"]
        self.assertEqual(r["supportedVersions"], [V])
        self.assertEqual(r["resultType"], "complete")
        self.assertEqual(r["cacheScope"], "private")
        self.assertEqual(r["_meta"][P + "serverInfo"]["name"], "fornixdb")
        st, hd, r = self.post("tools/list")
        self.assertEqual(st, 200)
        self.assertNotIn("Mcp-Session-Id", hd)
        self.assertEqual(r["result"]["resultType"], "complete")
        self.assertEqual(r["result"]["cacheScope"], "private")
        self.assertTrue(r["result"]["tools"])
        st, _, r = self.post("tools/call", {"name": "remember", "arguments": {
            "title": "", "content": "made the new way"}})
        self.assertEqual(st, 200)
        self.assertFalse(r["result"]["isError"])
        self.assertEqual(r["result"]["resultType"], "complete")
        st, _, r = self.post("tools/call", {"name": "recall_memory", "arguments": {
            "query": "made the new way"}}, headers={"Mcp-Session-Id": "not-a-session"})
        self.assertEqual(st, 200)           # a session id sent anyway is ignored
        self.assertIn("made the new way", r["result"]["content"][0]["text"])

    def test_recent_writes_says_it_cannot_tell_conversations_apart(self):
        def text(name, **a):
            return self.post("tools/call", {"name": name, "arguments": a}
                             )[2]["result"]["content"][0]["text"]
        self.assertNotIn("this session", text("recent_writes"))
        text("remember", title="a", content="first talk")
        out = text("recent_writes")
        self.assertIn("first talk", out)
        self.assertIn("in any of its conversations", out)

    def test_a_version_not_spoken_is_answered_with_those_that_are(self):
        st, _, r = self.post("tools/list", m=meta("2031-01-01"),
                             headers={"MCP-Protocol-Version": "2031-01-01"})
        self.assertEqual(st, 400)
        self.assertEqual(r["error"]["code"], -32022)
        self.assertEqual(r["error"]["data"]["requested"], "2031-01-01")
        self.assertIn(V, r["error"]["data"]["supported"])
        self.assertIn("2025-11-25", r["error"]["data"]["supported"])
        # the same header on a request made the old way
        st, _, r = self.post("tools/list", m=False,
                             headers={"MCP-Protocol-Version": "2031-01-01"})
        self.assertEqual((st, r["error"]["code"]), (400, -32022))

    def test_headers_must_say_what_the_body_says(self):
        for kw in ({"drop": ("MCP-Protocol-Version",)},
                   {"headers": {"MCP-Protocol-Version": "2025-11-25"}},
                   {"drop": ("Mcp-Method",)},
                   {"headers": {"Mcp-Method": "tools/call"}}):
            st, _, r = self.post("tools/list", **kw)
            self.assertEqual((st, r["error"]["code"]), (400, -32020), kw)
        args = {"name": "recall_memory", "arguments": {"query": "x"}}
        for kw in ({"drop": ("Mcp-Name",)}, {"headers": {"Mcp-Name": "remember"}},
                   {"headers": {"Mcp-Name": "=?base64?!!!?="}}):
            st, _, r = self.post("tools/call", args, **kw)
            self.assertEqual((st, r["error"]["code"]), (400, -32020), kw)
        coded = "=?base64?" + base64.b64encode(b"recall_memory").decode() + "?="
        st, _, r = self.post("tools/call", args, headers={"Mcp-Name": coded})
        self.assertEqual(st, 200)

    def test_a_request_missing_a_needed_field_is_refused(self):
        st, _, r = self.post("tools/list", m=meta(caps=False))
        self.assertEqual((st, r["error"]["code"]), (400, -32602))
        st, _, r = self.post("tools/list", m=False)
        self.assertEqual((st, r["error"]["code"]), (400, -32602))
        st, _, r = self.post("initialize")
        self.assertEqual((st, r["error"]["code"]), (404, -32601))

    def test_a_notice_is_accepted(self):
        h = {"Authorization": f"Bearer {self.tok}", "MCP-Protocol-Version": V}
        st, _, b = call("POST", self.base + "/mcp", {
            "jsonrpc": "2.0", "method": "notifications/cancelled",
            "params": {"requestId": 1, "_meta": meta()}}, h)
        self.assertEqual((st, b), (202, b""))

    def test_nothing_without_a_token(self):
        st, _, _ = call("POST", self.base + "/mcp",
                        {"jsonrpc": "2.0", "id": 1, "method": "server/discover",
                         "params": {"_meta": meta()}},
                        {"MCP-Protocol-Version": V, "Mcp-Method": "server/discover"})
        self.assertEqual(st, 401)

    def test_the_handshake_still_works_beside_it(self):
        st, hd, r = self.rpc(self.tok, "initialize", {"protocolVersion": "2025-11-25"})
        self.assertEqual(st, 200)
        self.assertEqual(r["result"]["protocolVersion"], "2025-11-25")
        sid = {k.lower(): v for k, v in hd.items()}["mcp-session-id"]
        st, _, r = self.rpc(self.tok, "tools/list", sid=sid)
        self.assertEqual(st, 200)
        self.assertNotIn("resultType", r["result"])

    def test_the_log_names_the_app_and_the_reason(self):
        self.post("tools/call", {"name": "remember", "arguments": {
            "title": "", "content": "SECRET-PAYLOAD-43"}})
        self.post("tools/list", drop=("Mcp-Method",))
        log = ""
        for _ in range(100):
            if self.hub.log_path.exists():
                log = self.hub.log_path.read_text()
                if "Header mismatch" in log:
                    break
            time.sleep(0.02)
        self.assertIn('"app": "probe 9"', log)
        self.assertIn('"refused": "Header mismatch', log)
        self.assertNotIn("SECRET-PAYLOAD-43", log)

    def test_a_stale_session_id_does_not_hide_the_reason(self):
        st, _, r = self.post("tools/list", drop=("MCP-Protocol-Version",),
                             headers={"Mcp-Session-Id": "stale"})
        self.assertEqual((st, r["error"]["code"]), (400, -32020))

    def test_a_version_with_a_handshake_is_not_called_supported_this_way(self):
        st, _, r = self.post("tools/list", m=meta("2025-06-18"),
                             headers={"MCP-Protocol-Version": "2025-06-18"})
        self.assertEqual((st, r["error"]["code"]), (400, -32022))
        self.assertEqual(r["error"]["data"]["supported"], [V])

    def test_odd_requests_made_the_old_way_get_an_answer_not_a_fault(self):
        h = {"Authorization": f"Bearer {self.tok}"}
        for body in ({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": [1]},
                     {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": [1]},
                     {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": ["x"]}},
                     {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": "recall_memory", "arguments": "abc"}}):
            st, _, _ = call("POST", self.base + "/mcp", body, h)
            self.assertEqual(st, 200, body)
        st, _, _ = call("POST", self.base + "/mcp",
                        {"jsonrpc": "2.0", "id": 1, "method": "x" * 5000}, h)
        self.assertLess(st, 500)
        log = ""
        for _ in range(100):
            if self.hub.log_path.exists():
                log = self.hub.log_path.read_text()
                if "xxxx" in log:
                    break
            time.sleep(0.02)
        self.assertNotIn("x" * 100, log)
