"""The hosted server, end to end over real HTTP on a loopback port: nothing is
reachable without a token, OAuth works the way MCP clients drive it, and a
remote client can do less than a local one."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import base64
import hashlib
import json
import os
import secrets
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import auth as authmod
from fornixdb.adapters.mcp_http import Hub, make_server
from fornixdb.auth import AuthStore, totp_at
from fornixdb.core import MemoryStore

PW = "correct horse battery"
REDIRECT = "http://127.0.0.1:33418/callback"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def call(method, url, body=None, headers=None, form=False):
    data = None
    h = dict(headers or {})
    if body is not None:
        if form:
            data = urlencode(body).encode()
            h.setdefault("Content-Type", "application/x-www-form-urlencoded")
        else:
            data = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with _opener.open(req, timeout=10) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


class ServerCase(unittest.TestCase):
    limits = None
    trust_proxy = False

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.db = str(d / "fornix.db")
        MemoryStore(db_path=self.db).close()
        self.auth = AuthStore(d / "auth.db")
        self.clock = [1_900_000_000.0]
        self._real_now = authmod._now
        authmod._now = lambda: self.clock[0]
        self.secret = self.auth.init_owner(PW, "http://127.0.0.1:0")
        self.hub = Hub(self.db, self.auth, shared=False, limits=self.limits,
                       trust_proxy=self.trust_proxy)
        self.srv = make_server(self.hub, "127.0.0.1", 0)
        port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{port}"
        self.auth.set("public_url", self.base)
        self.hub.allowed_origins = {self.base}
        threading.Thread(target=self.srv.serve_forever, args=(0.02,),
                         daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.hub.close()
        authmod._now = self._real_now
        self.auth.close()
        self.tmp.cleanup()

    # ---- helpers
    def totp(self):
        self.clock[0] += 31          # a fresh step each login (replay is refused)
        return totp_at(self.secret, int(self.clock[0] // 30))

    def register(self, redirect=REDIRECT, name="Test Client"):
        st, _, b = call("POST", self.base + "/oauth/register",
                        {"redirect_uris": [redirect], "client_name": name,
                         "token_endpoint_auth_method": "none"})
        return st, json.loads(b)

    def pkce(self):
        v = secrets.token_urlsafe(48)
        c = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).decode().rstrip("=")
        return v, c

    def authorize(self, cid, challenge, name="Laptop CC", pw=PW, code=None,
                  scope="memory.read memory.write", headers=None):
        form = {"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT,
                "code_challenge": challenge, "code_challenge_method": "S256",
                "state": "xyz", "scope": scope, "client_display_name": name,
                "password": pw, "totp": code or self.totp()}
        return call("POST", self.base + "/oauth/authorize", form, headers, form=True)

    def login(self, name="Laptop CC", scope="memory.read memory.write"):
        _, reg = self.register()
        v, c = self.pkce()
        st, h, _ = self.authorize(reg["client_id"], c, name=name, scope=scope)
        self.assertEqual(st, 302)
        q = parse_qs(urlsplit(h["Location"]).query)
        st, _, b = call("POST", self.base + "/oauth/token",
                        {"grant_type": "authorization_code", "code": q["code"][0],
                         "redirect_uri": REDIRECT, "client_id": reg["client_id"],
                         "code_verifier": v}, form=True)
        self.assertEqual(st, 200, b)
        return reg["client_id"], json.loads(b)

    def rpc(self, token, method, params=None, sid=None, mid=1):
        h = {"Authorization": f"Bearer {token}"}
        if sid:
            h["Mcp-Session-Id"] = sid
        msg = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            msg["params"] = params
        st, hd, b = call("POST", self.base + "/mcp", msg, h)
        return st, hd, (json.loads(b) if b else None)

    def tool(self, token, name, **args):
        st, _, r = self.rpc(token, "tools/call", {"name": name, "arguments": args})
        self.assertEqual(st, 200)
        return r


class TestNothingWithoutAuth(ServerCase):
    def test_mcp_without_token_is_401_and_points_at_discovery(self):
        st, h, _ = self.rpc("", "tools/list")
        self.assertEqual(st, 401)
        self.assertIn("resource_metadata=", h["WWW-Authenticate"])
        st, _, _ = call("POST", self.base + "/mcp", {"jsonrpc": "2.0", "id": 1,
                                                      "method": "tools/list"})
        self.assertEqual(st, 401)

    def test_bad_token_is_401(self):
        st, h, _ = self.rpc("not-a-real-token", "tools/list")
        self.assertEqual(st, 401)
        self.assertIn('error="invalid_token"', h["WWW-Authenticate"])

    def test_unknown_paths_404_and_health_says_only_ok(self):
        self.assertEqual(call("GET", self.base + "/store/fornix.db")[0], 404)
        st, _, b = call("GET", self.base + "/healthz")
        self.assertEqual((st, b), (200, b"ok"))

    def test_get_mcp_is_405(self):
        self.assertEqual(call("GET", self.base + "/mcp")[0], 405)

    def test_discovery_documents(self):
        _, _, b = call("GET", self.base + "/.well-known/oauth-protected-resource")
        prm = json.loads(b)
        self.assertEqual(prm["resource"], self.base + "/mcp")
        _, _, b = call("GET", self.base + "/.well-known/oauth-authorization-server")
        asm = json.loads(b)
        self.assertEqual(asm["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(asm["registration_endpoint"], self.base + "/oauth/register")


class TestOAuthFlow(ServerCase):
    limits = {"authorize": (100.0, 100)}     # test the account lock, not the IP limit
    def test_registration_refuses_a_foreign_redirect(self):
        st, r = self.register("https://evil.example/cb")
        self.assertEqual((st, r["error"]), (400, "invalid_redirect_uri"))
        st, r = self.register()
        self.assertEqual(st, 201)

    def test_consent_page_shows_the_client_and_never_redirects_on_bad_client(self):
        _, reg = self.register(name="Some Desktop App")
        _, c = self.pkce()
        q = urlencode({"response_type": "code", "client_id": reg["client_id"],
                       "redirect_uri": REDIRECT, "code_challenge": c,
                       "code_challenge_method": "S256", "state": "s"})
        st, h, b = call("GET", self.base + "/oauth/authorize?" + q)
        self.assertEqual(st, 200)
        self.assertIn(b"Some Desktop App", b)
        self.assertEqual(h.get("X-Frame-Options"), "DENY")
        bad = q.replace("callback", "elsewhere")
        st, h, _ = call("GET", self.base + "/oauth/authorize?" + bad)
        self.assertEqual(st, 400)
        self.assertNotIn("Location", h)

    def test_plain_pkce_is_redirected_back_as_an_error(self):
        _, reg = self.register()
        q = urlencode({"response_type": "code", "client_id": reg["client_id"],
                       "redirect_uri": REDIRECT, "code_challenge": "x",
                       "code_challenge_method": "plain", "state": "s"})
        st, h, _ = call("GET", self.base + "/oauth/authorize?" + q)
        self.assertEqual(st, 302)
        self.assertIn("error=invalid_request", h["Location"])

    def test_wrong_password_or_code_gets_no_code(self):
        _, reg = self.register()
        _, c = self.pkce()
        st, h, _ = self.authorize(reg["client_id"], c, pw="wrong password!!")
        self.assertEqual(st, 401)
        self.assertNotIn("Location", h)
        st, _, _ = self.authorize(reg["client_id"], c, code="000000")
        self.assertEqual(st, 401)

    def test_a_used_totp_code_cannot_be_replayed(self):
        _, reg = self.register()
        _, c = self.pkce()
        code = self.totp()
        self.assertEqual(self.authorize(reg["client_id"], c, code=code)[0], 302)
        self.assertEqual(self.authorize(reg["client_id"], c, name="Other",
                                        code=code)[0], 401)

    def test_login_locks_after_repeated_failures(self):
        _, reg = self.register()
        _, c = self.pkce()
        for _ in range(authmod.LOGIN_MAX_FAILS):
            self.authorize(reg["client_id"], c, pw="wrong password!!")
        st, _, b = self.authorize(reg["client_id"], c)     # right password, now locked
        self.assertEqual(st, 401)
        self.assertIn(b"too many failed logins", b)

    def test_the_bare_server_address_is_the_mcp_endpoint_too(self):
        # A connector configured as https://host (no /mcp) must work.
        for path in ("/", ""):
            st, h, _ = call("POST", self.base + path, {},
                            )
            self.assertEqual(st, 401)                 # MCP, asking for a token
            self.assertIn("resource_metadata", h.get("WWW-Authenticate", ""))
        st, h, _ = call("GET", self.base + "/")
        self.assertEqual((st, h.get("Allow")), (405, "POST, DELETE"))

    def test_a_browser_can_post_the_consent_form(self):
        # A browser sends the Origin its referrer policy allows. Under
        # no-referrer that is the literal "null", which the origin check
        # refuses: the page must use a policy that sends the real origin.
        _, reg = self.register()
        _, c = self.pkce()
        q = urlencode({"response_type": "code", "client_id": reg["client_id"],
                       "redirect_uri": REDIRECT, "code_challenge": c,
                       "code_challenge_method": "S256", "state": "xyz"})
        st, h, _ = call("GET", self.base + "/oauth/authorize?" + q)
        self.assertEqual(st, 200)
        policy = h["Referrer-Policy"]
        self.assertIn(policy, ("same-origin", "strict-origin",
                               "strict-origin-when-cross-origin", "origin"))
        st, _, _ = self.authorize(reg["client_id"], c, headers={"Origin": self.base})
        self.assertEqual(st, 302)
        st, _, _ = self.authorize(reg["client_id"], c, headers={"Origin": "null"})
        self.assertEqual(st, 403)          # what no-referrer would have produced

    def test_full_flow_and_pkce_is_checked(self):
        _, reg = self.register()
        v, c = self.pkce()
        st, h, _ = self.authorize(reg["client_id"], c)
        q = parse_qs(urlsplit(h["Location"]).query)
        self.assertEqual(q["state"], ["xyz"])
        tok = {"grant_type": "authorization_code", "code": q["code"][0],
               "redirect_uri": REDIRECT, "client_id": reg["client_id"]}
        st, _, b = call("POST", self.base + "/oauth/token",
                        {**tok, "code_verifier": "wrong" * 10}, form=True)
        self.assertEqual((st, json.loads(b)["error"]), (400, "invalid_grant"))

    def test_a_code_works_once(self):
        _, reg = self.register()
        v, c = self.pkce()
        _, h, _ = self.authorize(reg["client_id"], c)
        q = parse_qs(urlsplit(h["Location"]).query)
        tok = {"grant_type": "authorization_code", "code": q["code"][0],
               "redirect_uri": REDIRECT, "client_id": reg["client_id"], "code_verifier": v}
        st, _, b = call("POST", self.base + "/oauth/token", tok, form=True)
        self.assertEqual(st, 200)
        first = json.loads(b)["access_token"]
        st, _, _ = call("POST", self.base + "/oauth/token", tok, form=True)
        self.assertEqual(st, 400)
        # ...and replaying it revokes what the first exchange issued
        self.assertEqual(self.rpc(first, "tools/list")[0], 401)

    def test_refresh_rotates_and_reuse_kills_the_grant(self):
        cid, t = self.login()
        st, _, b = call("POST", self.base + "/oauth/token",
                        {"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                         "client_id": cid}, form=True)
        self.assertEqual(st, 200)
        t2 = json.loads(b)
        self.assertNotEqual(t2["refresh_token"], t["refresh_token"])
        self.assertEqual(self.rpc(t2["access_token"], "tools/list")[0], 200)
        st, _, _ = call("POST", self.base + "/oauth/token",
                        {"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                         "client_id": cid}, form=True)
        self.assertEqual(st, 400)
        self.assertEqual(self.rpc(t2["access_token"], "tools/list")[0], 401)

    def test_access_tokens_expire(self):
        _, t = self.login()
        self.clock[0] += authmod.ACCESS_TTL + 1
        self.assertEqual(self.rpc(t["access_token"], "tools/list")[0], 401)


class TestMcpOverHttp(ServerCase):
    def test_initialize_negotiates_version_and_issues_a_session(self):
        _, t = self.login()
        st, h, r = self.rpc(t["access_token"], "initialize",
                            {"protocolVersion": "2025-06-18", "capabilities": {},
                             "clientInfo": {"name": "t", "version": "1"}})
        self.assertEqual(st, 200)
        self.assertEqual(r["result"]["protocolVersion"], "2025-06-18")
        sid = h["Mcp-Session-Id"]
        self.assertEqual(self.rpc(t["access_token"], "tools/list", sid=sid)[0], 200)
        self.assertEqual(self.rpc(t["access_token"], "tools/list", sid="bogus")[0], 404)
        st, _, _ = call("DELETE", self.base + "/mcp", None,
                        {"Authorization": f"Bearer {t['access_token']}",
                         "Mcp-Session-Id": sid})
        self.assertEqual(st, 204)
        self.assertEqual(self.rpc(t["access_token"], "tools/list", sid=sid)[0], 404)

    def test_notification_is_202(self):
        _, t = self.login()
        st, _, _ = call("POST", self.base + "/mcp",
                        {"jsonrpc": "2.0", "method": "notifications/initialized"},
                        {"Authorization": f"Bearer {t['access_token']}"})
        self.assertEqual(st, 202)

    def test_server_side_tools_are_neither_listed_nor_callable(self):
        _, t = self.login()
        _, _, r = self.rpc(t["access_token"], "tools/list")
        names = {x["name"] for x in r["result"]["tools"]}
        self.assertIn("remember", names)
        for denied in ("import_markdown", "export_markdown", "shrink_memory", "look"):
            self.assertNotIn(denied, names)
        r = self.tool(t["access_token"], "export_markdown", out_dir="/tmp/x")
        self.assertEqual(r["error"]["code"], -32602)

    def test_writes_carry_the_client_name_and_its_own_rows_are_unmarked(self):
        _, a = self.login("Laptop CC")
        _, b = self.login("Web Assistant")
        r = self.tool(a["access_token"], "remember", title="", content="the gate code changed")
        self.assertIn("stored #", r["result"]["content"][0]["text"])
        s = MemoryStore(db_path=self.db)
        try:
            row = s.conn.execute("SELECT writer, source FROM memory").fetchone()
        finally:
            s.close()
        self.assertEqual((row[0], row[1]), ("Laptop CC", "mcp-http"))
        mine = self.tool(a["access_token"], "recall_memory", query="gate code")
        theirs = self.tool(b["access_token"], "recall_memory", query="gate code")
        self.assertNotIn("[by Laptop CC]", mine["result"]["content"][0]["text"])
        self.assertIn("[by Laptop CC]", theirs["result"]["content"][0]["text"])

    def test_read_only_token_cannot_write(self):
        cid, tok = self.auth.create_static("Reader", "memory.read")
        r = self.tool(tok, "remember", title="", content="should not land")
        self.assertTrue(r["result"]["isError"])
        self.assertIn("memory.write", r["result"]["content"][0]["text"])
        _, _, lst = self.rpc(tok, "tools/list")
        self.assertNotIn("remember", {x["name"] for x in lst["result"]["tools"]})
        self.assertIn("recall_memory", {x["name"] for x in lst["result"]["tools"]})

    def test_revoking_a_client_and_locking_the_server(self):
        cid, t = self.login()
        _, tok = self.auth.create_static("Desk", "memory.read memory.write")
        self.auth.revoke_client(cid)
        self.assertEqual(self.rpc(t["access_token"], "tools/list")[0], 401)
        self.assertEqual(self.rpc(tok, "tools/list")[0], 200)
        self.auth.set_locked(True)
        self.assertEqual(self.rpc(tok, "tools/list")[0], 401)
        self.auth.set_locked(False)
        self.assertEqual(self.rpc(tok, "tools/list")[0], 200)

    def test_foreign_origin_is_refused(self):
        _, tok = self.auth.create_static("Desk")
        st, _, _ = call("POST", self.base + "/mcp",
                        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        {"Authorization": f"Bearer {tok}", "Origin": "https://evil.example"})
        self.assertEqual(st, 403)

    def test_access_log_records_calls_but_never_their_content(self):
        _, tok = self.auth.create_static("Desk")
        self.tool(tok, "remember", title="", content="SECRET-PAYLOAD-42")
        log = ""
        for _ in range(100):      # the line is written just after the response
            if self.hub.log_path.exists():
                log = self.hub.log_path.read_text()
                if '"tool": "remember"' in log:
                    break
            time.sleep(0.02)
        self.assertIn('"tool": "remember"', log)
        self.assertIn('"client": "Desk"', log)
        self.assertNotIn("SECRET-PAYLOAD-42", log)

    def test_access_log_says_why_a_request_got_400(self):
        _, tok = self.auth.create_static("Desk")
        st, _, _ = call("POST", self.base + "/mcp",
                        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        {"Authorization": f"Bearer {tok}",
                         "MCP-Protocol-Version": "1900-01-01"})
        self.assertEqual(st, 400)
        log = ""
        for _ in range(100):
            if self.hub.log_path.exists():
                log = self.hub.log_path.read_text()
                if '"status": 400' in log:
                    break
            time.sleep(0.02)
        self.assertIn('"refused": "MCP-Protocol-Version 1900-01-01"', log)

    def test_concurrent_clients_write_without_losing_rows(self):
        toks = [self.auth.create_static(f"Client {i}")[1] for i in range(4)]
        errs = []

        def work(tok, i):
            try:
                for j in range(10):
                    r = self.tool(tok, "remember", title="", content=f"note {i}-{j}")
                    if r["result"]["isError"]:
                        errs.append(r)
            except Exception as e:      # surfaced below
                errs.append(e)
        ts = [threading.Thread(target=work, args=(t, i)) for i, t in enumerate(toks)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errs, [])
        s = MemoryStore(db_path=self.db)
        try:
            n = s.conn.execute("SELECT COUNT(*), COUNT(DISTINCT writer) FROM memory").fetchone()
        finally:
            s.close()
        self.assertEqual((n[0], n[1]), (40, 4))


class TestRateLimits(ServerCase):
    limits = {"mcp": (0.001, 3), "register": (0.001, 2)}

    def test_mcp_calls_past_the_burst_get_429(self):
        _, tok = self.auth.create_static("Desk")
        codes = [self.rpc(tok, "tools/list")[0] for _ in range(5)]
        self.assertEqual(codes[:3], [200, 200, 200])
        self.assertEqual(codes[3], 429)

    def test_login_attempts_are_limited_per_address(self):
        _, reg = self.register()
        _, c = self.pkce()
        codes = [self.authorize(reg["client_id"], c, pw="wrong password!!")[0]
                 for _ in range(6)]
        self.assertEqual(codes[-1], 429)

    def test_registration_is_limited(self):
        codes = [self.register()[0] for _ in range(3)]
        self.assertEqual(codes, [201, 201, 429])


class TestBindPolicy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.auth = AuthStore(Path(self.tmp.name) / "auth.db")

    def tearDown(self):
        self.auth.close()
        self.tmp.cleanup()

    def test_refuses_to_run_before_init(self):
        hub = Hub(str(Path(self.tmp.name) / "f.db"), self.auth, shared=False)
        with self.assertRaises(SystemExit):
            make_server(hub, "127.0.0.1", 0)

    def test_plain_http_on_a_network_address_needs_the_explicit_flag(self):
        self.auth.init_owner(PW, "http://lan-host:8765")
        hub = Hub(str(Path(self.tmp.name) / "f.db"), self.auth, shared=False)
        with self.assertRaises(SystemExit) as cm:
            make_server(hub, "0.0.0.0", 0)
        self.assertIn("--insecure-lan", str(cm.exception))
        # with the flag it is allowed. Checked without really listening on every
        # interface: a real 0.0.0.0 bind makes Windows Firewall add an inbound
        # rule for the Python interpreter.
        from unittest import mock
        from fornixdb.adapters import mcp_http as mh
        with mock.patch.object(mh, "_Server") as fake:
            make_server(hub, "0.0.0.0", 0, insecure_lan=True)
        self.assertEqual(fake.call_args[0][0], ("0.0.0.0", 0))

    def test_short_owner_password_is_refused(self):
        with self.assertRaises(ValueError):
            self.auth.init_owner("short", "http://127.0.0.1:1")


if __name__ == "__main__":
    unittest.main()
