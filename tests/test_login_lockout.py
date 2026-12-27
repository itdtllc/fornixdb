"""Owner-login lockout can't be turned against the owner: wrong logins hold
only their own source (with exponential backoff), a global breaker needs a
wide attack, and a known-device cookie or a trusted address passes every hold
but still needs the password and a fresh code."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import auth as authmod
from fornixdb.auth import AuthError, AuthStore, source_key, totp_at
from fornixdb.cli import main as cli_main

from test_mcp_http import PW, ServerCase

ATTACKER = "203.0.113.9"


def read_log(path, until, timeout=10.0):
    """The access log once `until(text)` holds. The server writes a request's
    line after its response is sent, so a reader can get there first."""
    import time
    deadline = time.monotonic() + timeout
    text = ""
    while time.monotonic() < deadline:
        text = path.read_text() if path.exists() else ""
        if until(text):
            return text
        time.sleep(0.05)
    return text
OWNER = "198.51.100.7"


class AuthCase(unittest.TestCase):
    """AuthStore alone, on a fake clock."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "auth.db"
        self.auth = AuthStore(self.path)
        self.secret = self.auth.init_owner(PW, "https://mem.example.com")
        self.now = 1_900_000_000.0

    def tearDown(self):
        self.auth.close()
        self.tmp.cleanup()

    def code(self):
        self.now += 31
        return totp_at(self.secret, int(self.now // 30))

    def good(self, ip=OWNER, device=None):
        return self.auth.check_owner(PW, self.code(), ip=ip, device=device, now=self.now)

    def bad(self, ip=ATTACKER, device=None):
        with self.assertRaises(AuthError) as cm:
            self.auth.check_owner("wrong password!!", "000000", ip=ip,
                                  device=device, now=self.now)
        return cm.exception.reason

    def held_for(self, ip=ATTACKER):
        r = self.auth.conn.execute("SELECT locked_until FROM login_source WHERE key = ?",
                                   (source_key(ip),)).fetchone()
        return max(0.0, r[0] - self.now) if r else 0


class TestPerSourceBackoff(AuthCase):
    def test_a_strangers_guessing_never_locks_out_another_address(self):
        for _ in range(authmod.LOGIN_MAX_FAILS * 3):
            self.bad()
        self.assertEqual(self.bad(), "locked_source")
        self.assertIsNone(self.good(OWNER))           # the owner logs in regardless

    def test_backoff_doubles_then_caps(self):
        holds = []
        for _ in range(9):
            for _ in range(authmod.LOGIN_MAX_FAILS):
                self.bad()
            holds.append(round(self.held_for()))
            self.now += self.held_for() + 1           # wait the hold out
        self.assertEqual(holds[:4], [60, 120, 240, 480])
        self.assertEqual(holds[-1], authmod.LOGIN_BACKOFF_MAX)

    def test_a_held_attempt_is_refused_even_with_the_right_password(self):
        for _ in range(authmod.LOGIN_MAX_FAILS):
            self.bad()
        with self.assertRaises(AuthError) as cm:
            self.good(ATTACKER)
        self.assertEqual(cm.exception.reason, "locked_source")

    def test_backoff_decays_after_a_quiet_period(self):
        for _ in range(3):
            for _ in range(authmod.LOGIN_MAX_FAILS):
                self.bad()
            self.now += self.held_for() + 1
        self.now += authmod.LOGIN_QUIET_RESET + 1
        for _ in range(authmod.LOGIN_MAX_FAILS - 1):
            self.bad()
        self.assertEqual(self.held_for(), 0)          # the count started fresh
        self.bad()
        self.assertEqual(round(self.held_for()), authmod.LOGIN_BACKOFF_BASE)

    def test_success_clears_that_sources_count(self):
        for _ in range(authmod.LOGIN_MAX_FAILS - 1):
            self.bad(OWNER)
        self.good(OWNER)
        for _ in range(authmod.LOGIN_MAX_FAILS - 1):
            self.bad(OWNER)
        self.assertEqual(self.held_for(OWNER), 0)

    def test_ipv6_is_keyed_by_its_64(self):
        self.assertEqual(source_key("2001:db8:1:2::1"), source_key("2001:db8:1:2:ffff::9"))
        self.assertNotEqual(source_key("2001:db8:1:2::1"), source_key("2001:db8:1:3::1"))
        self.assertEqual(source_key("::ffff:203.0.113.9"), source_key("203.0.113.9"))
        for i in range(authmod.LOGIN_MAX_FAILS):
            self.bad(f"2001:db8:1:2::{i + 1:x}")       # rotating inside one /64
        self.assertEqual(self.bad("2001:db8:1:2::abcd"), "locked_source")

    def test_the_legacy_global_lock_is_dropped_on_open(self):
        self.auth.set("login_locked_until", str(self.now + 900))
        self.auth.set("login_fails", "4")
        self.auth.close()
        self.auth = AuthStore(self.path)
        self.assertIsNone(self.auth.get("login_locked_until"))
        self.assertIsNone(self.good())

    def test_replay_and_generic_message_still_hold(self):
        c = self.code()
        self.auth.check_owner(PW, c, ip=OWNER, now=self.now)
        with self.assertRaises(AuthError) as cm:
            self.auth.check_owner(PW, c, ip=OWNER, now=self.now)
        self.assertEqual(cm.exception.description, "wrong password or code")


class TestGlobalBreaker(AuthCase):
    def setUp(self):
        # Hundreds of wrong logins, and only how they are counted matters here:
        # a cheap hash (its cost is stored with it). The other classes keep the real one.
        super().setUp()
        self.auth.set("owner_password", authmod.hash_password(PW, n=2))

    def flood(self, sources=2 * authmod.LOGIN_GLOBAL_SOURCES,
              total=authmod.LOGIN_GLOBAL_FAILS):
        # each source counts at most LOGIN_MAX_FAILS before its own hold
        per = -(-total // sources)
        for i in range(sources):
            for _ in range(per):
                try:
                    self.auth.check_owner("nope nope nope", "000000",
                                          ip=f"192.0.2.{i + 1}", now=self.now)
                except AuthError:
                    pass
            self.now += 0.5

    def test_a_few_sources_never_trip_it(self):
        for _ in range(12):                       # an hour of one narrow attack
            self.flood(sources=authmod.LOGIN_GLOBAL_SOURCES - 1, total=45)
            self.now += 300
        self.assertFalse(self.auth.global_tripped(self.now))
        self.assertIsNone(self.good("198.51.100.200"))

    def test_a_wide_attack_holds_unknown_sources_only(self):
        dev = self.auth.issue_device(OWNER, now=self.now)
        self.auth.set_trusted_sources(["198.51.100.0/24"])
        self.flood()
        self.assertTrue(self.auth.global_tripped(self.now))
        self.assertEqual(self.bad("192.0.2.250"), "locked_global")
        self.assertEqual(self.good("192.0.2.251", device=dev),
                         dev.split(".")[0])                      # known device passes
        self.assertIsNone(self.good("198.51.100.42"))            # trusted source passes

    def test_it_clears_with_the_window_or_the_owner(self):
        self.flood()
        self.now += authmod.LOGIN_GLOBAL_WINDOW + 1
        self.assertFalse(self.auth.global_tripped(self.now))
        self.flood()
        self.assertTrue(self.auth.global_tripped(self.now))
        authmod_now = authmod._now
        authmod._now = lambda: self.now
        try:
            self.auth.clear_login_holds()
        finally:
            authmod._now = authmod_now
        self.assertFalse(self.auth.global_tripped(self.now + 1))


class TestKnownDevice(AuthCase):
    def test_a_device_passes_its_addresses_hold_but_needs_credentials(self):
        dev = self.auth.issue_device(ATTACKER, now=self.now)
        for _ in range(authmod.LOGIN_MAX_FAILS):
            self.bad(ATTACKER)                     # the address is now held
        self.assertEqual(self.bad(ATTACKER, device=dev), "bad_credentials")
        self.assertEqual(self.good(ATTACKER, device=dev), dev.split(".")[0])

    def test_a_device_has_its_own_backoff(self):
        dev = self.auth.issue_device(OWNER, now=self.now)
        for _ in range(authmod.LOGIN_MAX_FAILS):
            self.bad(OWNER, device=dev)
        self.assertEqual(self.bad(OWNER, device=dev), "locked_device")
        self.assertIsNone(self.good("198.51.100.8"))   # other browsers unaffected

    def test_forged_expired_and_revoked_cookies_count_as_none(self):
        dev = self.auth.issue_device(OWNER, now=self.now)
        did = dev.split(".")[0]
        self.assertIsNone(self.good(device=did + ".forged"))
        self.assertIsNone(self.good(device="garbage"))
        self.assertEqual(self.auth.revoke_device(did), 1)
        self.assertIsNone(self.good(device=dev))
        dev2 = self.auth.issue_device(OWNER, now=self.now)
        self.now += authmod.DEVICE_TTL + 1
        self.assertIsNone(self.good(device=dev2))

    def test_cookie_secret_is_stored_hashed(self):
        dev = self.auth.issue_device(OWNER, now=self.now)
        raw = self.path.read_bytes() + (self.path.with_name("auth.db-wal").read_bytes()
                                        if self.path.with_name("auth.db-wal").exists() else b"")
        self.assertNotIn(dev.split(".")[1].encode(), raw)


class TestTrustedSources(AuthCase):
    def test_trusted_address_is_never_held_but_needs_credentials(self):
        self.auth.set_trusted_sources(["198.51.100.7"])
        for _ in range(authmod.LOGIN_MAX_FAILS * 2):
            self.assertEqual(self.bad(OWNER), "bad_credentials")
        self.assertIsNone(self.good(OWNER))

    def test_nothing_is_trusted_by_default_not_even_loopback(self):
        self.assertFalse(self.auth.is_trusted("127.0.0.1"))
        for _ in range(authmod.LOGIN_MAX_FAILS):
            self.bad("127.0.0.1")
        self.assertEqual(self.bad("127.0.0.1"), "locked_source")


class TestTokenCreateCli(AuthCase):
    """`server token create` must never print a token more than once: one
    redacted line once left a second copy (in the usage hint) in a transcript."""
    def setUp(self):
        super().setUp()
        from fornixdb.core import MemoryStore
        self.store = str(self.path.with_name("fornix.db"))
        MemoryStore(db_path=self.store).close()

    def cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = cli_main(["--db", self.store, "server", "--auth-db", str(self.path),
                           "token", "create", *argv])
        return rc, out.getvalue()

    def _tokens(self, out):
        import re
        return re.findall(r"[A-Za-z0-9_-]{40,}", out)

    def test_the_token_appears_on_exactly_one_line(self):
        rc, out = self.cli("--name", "box")
        self.assertEqual(rc, 0)
        toks = self._tokens(out)
        self.assertEqual(len(toks), 1, out)
        self.assertEqual(sum(toks[0] in line for line in out.splitlines()), 1)
        self.assertIn("Bearer <the token>", out)

    def test_out_writes_the_file_owner_only_and_prints_no_token(self):
        f = self.path.with_name("tokens") / "box.token"
        rc, out = self.cli("--name", "box", "--out", str(f))
        self.assertEqual(rc, 0)
        tok = f.read_text().strip()
        self.assertGreaterEqual(len(tok), 40)
        self.assertNotIn(tok, out)
        self.assertEqual(self._tokens(out), [])
        if os.name == "posix":
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        from fornixdb.auth import AuthStore
        a = AuthStore(str(self.path))
        try:
            self.assertEqual(a.authenticate(tok).name, "box")
        finally:
            a.close()

    def test_out_refuses_an_existing_file_and_makes_no_client(self):
        f = self.path.with_name("exists.token")
        f.write_text("keep me")
        rc, out = self.cli("--name", "box2", "--out", str(f))
        self.assertEqual(rc, 1)
        self.assertEqual(f.read_text(), "keep me")
        from fornixdb.auth import AuthStore
        a = AuthStore(str(self.path))
        try:
            self.assertNotIn("box2", [c["display_name"] for c in a.clients()])
        finally:
            a.close()


class TestLoginsCli(AuthCase):
    def setUp(self):
        super().setUp()
        from fornixdb.core import MemoryStore
        self.store = str(self.path.with_name("fornix.db"))
        MemoryStore(db_path=self.store).close()
    def cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = cli_main(["--db", self.store, "server", "--auth-db", str(self.path),
                           *argv])
        return rc, out.getvalue()

    def test_clear_lifts_holds_and_status_shows_them(self):
        real = authmod._now
        authmod._now = lambda: self.now
        try:
            for _ in range(authmod.LOGIN_MAX_FAILS):
                self.bad()
            rc, out = self.cli("logins")
            self.assertEqual(rc, 0)
            self.assertIn(source_key(ATTACKER), out)
            self.assertIn("bad_credentials", out)
            self.assertNotIn("wrong password", out)
            rc, out = self.cli("status")
            self.assertIn("1 source(s) held", out)
            rc, out = self.cli("logins", "--clear", "--ip", ATTACKER)
            self.assertEqual((rc, "lifted 1 hold(s)" in out), (0, True))
            self.assertIsNone(self.good(ATTACKER))
            for _ in range(authmod.LOGIN_MAX_FAILS):
                self.bad()
            rc, out = self.cli("logins", "--clear")
            self.assertIn("global breaker reset", out)
            self.assertIsNone(self.good(ATTACKER))
        finally:
            authmod._now = real

    def test_trust_and_devices_verbs(self):
        rc, out = self.cli("trust", "--add", "198.51.100.7", "--add", "10.0.0.0/8")
        self.assertIn("10.0.0.0/8, 198.51.100.7/32", out)
        rc, out = self.cli("trust", "--remove", "10.0.0.0/8")
        self.assertIn("trusted: 198.51.100.7/32", out)
        self.assertEqual(self.cli("trust", "--add", "not-an-ip")[0], 1)
        dev = self.auth.issue_device(OWNER)
        rc, out = self.cli("devices")
        self.assertIn(dev.split(".")[0], out)
        rc, out = self.cli("devices", "--revoke", "all")
        self.assertIn("revoked 1", out)


class TestRedirectsCli(TestLoginsCli):
    def test_redirects_change_in_place_and_keep_the_login(self):
        before = (self.auth.get("owner_password"), self.auth.get("totp_secret"))
        rc, out = self.cli("redirects", "--add", "https://client.example.com/callback")
        self.assertEqual(rc, 0, out)
        self.assertIn("https://client.example.com/callback", out)
        self.assertTrue(self.auth.redirect_allowed("https://client.example.com/callback"))
        self.assertEqual(before, (self.auth.get("owner_password"),
                                  self.auth.get("totp_secret")))
        self.assertEqual(self.cli("redirects", "--add", "http://client.example.com/cb")[0], 1)
        rc, out = self.cli("redirects", "--remove", "https://client.example.com/callback")
        self.assertFalse(self.auth.redirect_allowed("https://client.example.com/callback"))


class TestOverHttp(ServerCase):
    """Behind a reverse proxy (`--trust-proxy`), the way the hosted server runs."""
    trust_proxy = True
    limits = {"authorize": (100.0, 1000),          # the limiter is not what's tested
              "register": (100.0, 1000)}

    def as_ip(self, ip, cookie=None, spoof=None):
        h = {"X-Forwarded-For": (f"{spoof}, " if spoof else "") + ip}
        if cookie:
            h["Cookie"] = cookie
        return h

    def try_login(self, ip, pw=PW, cookie=None, spoof=None):
        _, reg = self.register()
        _, c = self.pkce()
        return self.authorize(reg["client_id"], c, pw=pw, name=reg["client_id"][-12:],
                              headers=self.as_ip(ip, cookie, spoof))

    def test_an_attacker_cannot_lock_the_owner_out(self):
        for _ in range(authmod.LOGIN_MAX_FAILS):
            self.assertEqual(self.try_login(ATTACKER, pw="wrong password!!")[0], 401)
        st, _, b = self.try_login(ATTACKER)
        self.assertEqual(st, 401)
        self.assertIn(b"too many failed logins", b)
        self.assertEqual(self.try_login(OWNER)[0], 302)

    def test_a_spoofed_forwarded_for_cannot_dodge_the_hold(self):
        # nginx APPENDS the real peer; whatever the client sent comes first
        for i in range(authmod.LOGIN_MAX_FAILS):
            self.try_login(ATTACKER, pw="wrong password!!", spoof=f"192.0.2.{i}")
        st, _, b = self.try_login(ATTACKER, spoof=OWNER)
        self.assertEqual(st, 401)
        self.assertIn(b"too many failed logins", b)

    def test_login_sets_a_device_cookie_that_passes_a_hold(self):
        st, h, _ = self.try_login(OWNER)
        self.assertEqual(st, 302)
        sc = h["Set-Cookie"]
        self.assertIn("HttpOnly", sc)
        self.assertIn("SameSite=Strict", sc)
        self.assertIn("Path=/oauth/authorize", sc)
        self.assertNotIn("Secure", sc)                   # http public URL in tests
        cookie = sc.split(";")[0]
        for _ in range(authmod.LOGIN_MAX_FAILS):         # LAN shares one WAN IP
            self.try_login(OWNER, pw="wrong password!!")
        self.assertEqual(self.try_login(OWNER)[0], 401)  # held, no cookie
        self.assertEqual(self.try_login(OWNER, pw="wrong password!!",
                                        cookie=cookie)[0], 401)
        st, h, _ = self.try_login(OWNER, cookie=cookie)
        self.assertEqual(st, 302)
        self.assertNotIn("Set-Cookie", h)                # known: not re-issued

    def test_refusals_are_logged_with_a_reason_and_no_secrets(self):
        for _ in range(authmod.LOGIN_MAX_FAILS + 1):
            self.try_login(ATTACKER, pw="wrong password!!")
        self.try_login(OWNER)
        text = read_log(self.hub.log_path, lambda t: '"login": "ok"' in t)
        lines = [json.loads(x) for x in text.splitlines()]
        logins = [x for x in lines if "login" in x]
        self.assertEqual([x.get("reason") for x in logins if x["login"] == "fail"],
                         ["bad_credentials"] * authmod.LOGIN_MAX_FAILS + ["locked_source"])
        self.assertTrue(all(x["ip"] == ATTACKER for x in logins if x["login"] == "fail"))
        ok = [x for x in logins if x["login"] == "ok"]
        self.assertEqual((ok[0]["ip"], ok[0]["device"]), (OWNER, "new"))
        self.assertNotIn("wrong password", text)


class TestRefusedRegistrationIsLogged(ServerCase):
    def test_the_refused_redirect_uri_is_in_the_access_log(self):
        st, _ = self.register(redirect="https://unknown.example.com/cb")
        self.assertEqual(st, 400)
        log = read_log(self.hub.log_path, lambda t: "unknown.example.com" in t)
        self.assertIn("https://unknown.example.com/cb", log)


class TestWithoutTrustProxy(ServerCase):
    limits = {"authorize": (100.0, 1000), "register": (100.0, 1000)}

    def test_forwarded_for_is_ignored_when_not_behind_a_proxy(self):
        _, reg = self.register()
        _, c = self.pkce()
        for i in range(authmod.LOGIN_MAX_FAILS):
            self.authorize(reg["client_id"], c, pw="wrong password!!",
                           headers={"X-Forwarded-For": f"192.0.2.{i}"})
        st, _, _ = self.authorize(reg["client_id"], c,
                                  headers={"X-Forwarded-For": OWNER})
        self.assertEqual(st, 401)                      # all of it was 127.0.0.1


if __name__ == "__main__":
    unittest.main()
