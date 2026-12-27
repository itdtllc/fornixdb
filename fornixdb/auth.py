"""Who may reach a hosted FornixDB: the owner's login, the clients the owner
approved, and the tokens those clients hold. Stdlib only.

Kept in its OWN SQLite file (`auth.db`), never in the memory store, so a copy
of the store — a backup, a merge source, a file handed to another machine —
never carries credentials.

Single owner per server. The owner logs in at the authorization page with a
password (scrypt hash) plus a TOTP code from an authenticator app (RFC 6238).
That page is the only thing a stranger can reach, so it carries the real
security; client registration on its own grants nothing.

Failed logins are counted PER SOURCE (an IPv4 address, or an IPv6 /64), with
exponential backoff, so a stranger's guessing locks out only the stranger. A
global breaker trips only on a wide, many-source attack. Two paths are never
held by either lock: a browser that carries a known-device cookie (issued at a
successful owner login, stored hashed, revocable) and an address the owner
listed as trusted. Both still need the password and a fresh TOTP code.

Clients:
  * `oauth`  — registered by an MCP client through Dynamic Client Registration
               (RFC 7591), then approved by the owner at the login page, where
               the owner gives it a name. That name is its `writer` identity.
  * `static` — a personal bearer token made with `fornixdb server token create`
               for clients configured by hand (e.g. a header in an MCP config).

Tokens are random 256-bit strings, stored only as SHA-256 hashes. Access
tokens live an hour; refresh tokens 30 days and rotate on every use. A refresh
token presented twice means it leaked, so the whole grant is revoked.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import threading
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

from .db import refuse_emptied, without_disk_wait

ACCESS_TTL = 3600                 # 1 hour
REFRESH_TTL = 30 * 86400          # 30 days, rolling
CODE_TTL = 600                    # authorization codes: 10 minutes, single use
UNAPPROVED_CLIENT_TTL = 86400     # a registration nobody approved expires
LOGIN_MAX_FAILS = 5               # wrong logins from one source before it is held
LOGIN_BACKOFF_BASE = 60           # first hold; doubles on each further lock ...
LOGIN_BACKOFF_MAX = 3600          # ... up to an hour
LOGIN_QUIET_RESET = 6 * 3600      # a source quiet this long starts fresh
LOGIN_GLOBAL_WINDOW = 3600        # global breaker: this many failures ...
LOGIN_GLOBAL_FAILS = 100          # ... from at least this many sources, within
LOGIN_GLOBAL_SOURCES = 10         #     the window, hold every unknown source
LOGIN_FAIL_KEEP = 7 * 86400       # failed-login history kept for `server logins`
LOGIN_FAIL_MAX_ROWS = 100_000
DEVICE_TTL = 180 * 86400          # known-device cookie, rolling on each use
DEVICE_COOKIE = "fornixdb_device"
CLAIM_TTL = 3600                  # a computer's report of a save: an hour (the session may
                                  # be waiting for the owner to allow the call), one use
CLAIM_MAX = 500                   # reports one computer can have waiting
INTRO_TTL = 600                   # introduction codes: 10 minutes, single use
SENDER_IDLE = 30 * 86400          # an introduced sender lapses after this long unused
INBOX_STORES_MAX = 20             # stores one login may keep an inbox for
PASS_PREFIX = "fdbp_"             # an introduced sender's pass: recognisable, so a note that
                                  # quotes one can be refused

SCOPES = ("memory.read", "memory.write", "owner-admin")
DEFAULT_SCOPE = "memory.read memory.write"

# Redirect URIs a dynamically registered client may use. Loopback (any port)
# is how desktop MCP clients receive the code; the rest are web connectors.
# Extend per deployment with `fornixdb server init --allow-redirect URL`.
DEFAULT_REDIRECT_ALLOW = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)

_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS client (
    client_id     TEXT PRIMARY KEY,
    kind          TEXT NOT NULL CHECK (kind IN ('oauth', 'static')),
    client_name   TEXT,          -- what the client called itself at registration
    display_name  TEXT,          -- what the OWNER named it; the writer identity
    redirect_uris TEXT,          -- JSON list
    scope         TEXT NOT NULL DEFAULT 'memory.read memory.write',
    created       REAL NOT NULL,
    approved      REAL,          -- first owner consent
    revoked       REAL,
    last_seen     REAL,
    last_ip       TEXT,
    calls         INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS inbox (       -- what each push-only store asks for
    client_id TEXT NOT NULL,
    store     TEXT NOT NULL,            -- the store's identity: one token may serve several
    box       TEXT NOT NULL,            -- {"topics": [...], "from": [...]}
    seen      REAL NOT NULL,
    PRIMARY KEY (client_id, store)
);
CREATE TABLE IF NOT EXISTS code (
    code_hash      TEXT PRIMARY KEY,
    client_id      TEXT NOT NULL,
    redirect_uri   TEXT NOT NULL,
    challenge      TEXT NOT NULL,
    scope          TEXT NOT NULL,
    resource       TEXT,
    expires        REAL NOT NULL,
    used           REAL
);
CREATE TABLE IF NOT EXISTS token (
    token_hash  TEXT PRIMARY KEY,
    kind        TEXT NOT NULL CHECK (kind IN ('access', 'refresh')),
    client_id   TEXT NOT NULL,
    grant_id    TEXT NOT NULL,
    scope       TEXT NOT NULL,
    created     REAL NOT NULL,
    expires     REAL,           -- NULL = no expiry (static tokens)
    used        REAL,           -- refresh tokens: when rotated
    revoked     REAL
);
CREATE INDEX IF NOT EXISTS idx_token_grant ON token(grant_id);
CREATE INDEX IF NOT EXISTS idx_token_client ON token(client_id);
-- per-source login backoff: key is 'ip:<addr or /64>' or 'device:<id>'
CREATE TABLE IF NOT EXISTS login_source (
    key          TEXT PRIMARY KEY,
    fails        INTEGER NOT NULL DEFAULT 0,   -- wrong logins since the last hold
    strikes      INTEGER NOT NULL DEFAULT 0,   -- holds so far: the backoff exponent
    locked_until REAL NOT NULL DEFAULT 0,
    last_fail    REAL NOT NULL DEFAULT 0
);
-- every refused login: when, from where, why. Never the password or code.
CREATE TABLE IF NOT EXISTS login_fail (
    t       REAL NOT NULL,
    ip      TEXT,
    source  TEXT,          -- the backoff key it counted against, if any
    reason  TEXT NOT NULL  -- bad_credentials | locked_source | locked_device | locked_global
);
CREATE INDEX IF NOT EXISTS idx_login_fail_t ON login_fail(t);
-- browsers the owner has logged in from: the cookie secret is stored hashed
CREATE TABLE IF NOT EXISTS device (
    device_id   TEXT PRIMARY KEY,
    secret_hash TEXT NOT NULL,
    created     REAL NOT NULL,
    expires     REAL NOT NULL,
    last_used   REAL,
    last_ip     TEXT,
    revoked     REAL
);
-- "a session on this computer is about to save this": a fingerprint, no text
CREATE TABLE IF NOT EXISTS claim (
    id          INTEGER PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    client_id   TEXT NOT NULL,
    session     TEXT,
    created     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_claim_fp ON claim(fingerprint);
CREATE TABLE IF NOT EXISTS introduction (
    code_hash TEXT PRIMARY KEY,
    name      TEXT NOT NULL,
    expires   REAL NOT NULL,
    used      REAL
);
-- tokens the owner made for an AI assistant, not for a computer (create_static)
CREATE TABLE IF NOT EXISTS assistant (
    client_id TEXT PRIMARY KEY,
    created   REAL NOT NULL
);
-- who the owner introduced: the login alone can't tell one app from another
CREATE TABLE IF NOT EXISTS sender (
    sender_id     TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    client_id     TEXT NOT NULL,       -- the login it was introduced on
    pass_hash     TEXT NOT NULL UNIQUE,
    created       REAL NOT NULL,
    last_used     REAL NOT NULL,
    notes         INTEGER NOT NULL DEFAULT 0,
    conflicts     INTEGER NOT NULL DEFAULT 0,  -- its pass, on a save a computer claimed
    last_conflict REAL,
    ended         REAL,
    ended_why     TEXT                 -- owner | replaced
);
"""


class AuthError(Exception):
    """An OAuth error: `code` is the RFC 6749 error string."""

    def __init__(self, code: str, description: str = "", reason: str | None = None):
        super().__init__(description or code)
        self.code = code
        self.description = description
        self.reason = reason       # for the access log only; never shown to the caller


@dataclass
class Principal:
    """The authenticated caller of one request."""
    client_id: str
    name: str            # writer identity
    scope: frozenset
    kind: str
    assistant: bool = False     # a token made for an AI assistant, not for a computer


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> float:
    return time.time()


def source_key(ip: str | None) -> str | None:
    """The backoff key for a client address: the address itself for IPv4, its
    /64 for IPv6 (one host owns a whole /64, so per-address keys would let it
    rotate freely). None when there is no usable address."""
    if not ip:
        return None
    try:
        a = ipaddress.ip_address(ip.strip())
    except ValueError:
        return None
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    if a.version == 6:
        return "ip:" + str(ipaddress.ip_network(f"{a}/64", strict=False))
    return f"ip:{a}"


# --------------------------------------------------------------- passwords

_SCRYPT_MAXMEM = 128 * 1024 * 1024


def hash_password(pw: str, *, n: int = 2 ** 16) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=n, r=8, p=1, dklen=32,
                        maxmem=_SCRYPT_MAXMEM)
    return f"scrypt${n}${salt.hex()}${dk.hex()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        algo, n, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        n = int(n)
        if not (2 <= n <= 2 ** 20) or n & (n - 1):
            return False
        got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=n,
                             r=8, p=1, dklen=len(dk) // 2, maxmem=_SCRYPT_MAXMEM * 8)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got.hex(), dk)


# -------------------------------------------------------------------- TOTP

def new_totp_secret() -> str:
    return base64.b32encode(os.urandom(20)).decode().rstrip("=")


def totp_at(secret: str, step: int, digits: int = 6) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    mac = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    val = (struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(val).zfill(digits)


def totp_uri(secret: str, account: str, issuer: str = "FornixDB") -> str:
    return (f"otpauth://totp/{quote(issuer)}:{quote(account)}"
            f"?secret={secret}&issuer={quote(issuer)}&digits=6&period=30")


# ------------------------------------------------------------------- store

def redirect_well_formed(uri) -> bool:
    """Is this address exactly where a browser will go? No user name before an
    @, no backslash (browsers read it as a slash), no control character, space
    or #fragment. Plain http only to this computer itself."""
    if not isinstance(uri, str) or not uri or len(uri) > 2000 or "\\" in uri \
            or any(not "!" <= ch <= "~" for ch in uri):
        return False
    try:
        u = urlsplit(uri)
        u.port                                    # raises on a bad port
    except ValueError:
        return False
    if u.fragment or not u.hostname or "@" in u.netloc:
        return False
    if u.scheme == "http":
        return re.fullmatch(r"(127\.0\.0\.1|localhost|\[::1\])(:\d{1,5})?",
                            u.netloc, re.I) is not None
    return u.scheme == "https"


class AuthStore:
    """auth.db. One connection per thread (the HTTP server is threaded)."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path).expanduser()
        self._local = threading.local()
        # every thread's connection, so close() can release them all and a
        # thread-per-request server never piles up handles (see MemoryStore)
        self._conns: list = []
        self._conns_lock = threading.Lock()
        refuse_emptied(self.path, back="Stop the server and move both to a safe place. Then copy "
                       "your backup of this file here, or set the server up again: "
                       "fornixdb server init")
        creating = not self.path.exists()
        if creating:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with without_disk_wait(self.conn, new_store=True) if creating else contextlib.nullcontext():
            self.conn.executescript(_SCHEMA)
        # 1.12.0.dev4 and earlier kept ONE global lock that any stranger could
        # trip; it is replaced by per-source backoff, so its keys are dropped.
        with self.conn:
            self.conn.execute("DELETE FROM meta WHERE key IN "
                              "('login_fails', 'login_locked_until')")
        if creating:
            from .db import _restrict_to_owner
            _restrict_to_owner(self.path)

    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
            c.row_factory = sqlite3.Row
            self._local.conn = c
            with self._conns_lock:
                dead = [dc for t, dc in self._conns if not t.is_alive()]
                self._conns = [(t, dc) for t, dc in self._conns if t.is_alive()]
                self._conns.append((threading.current_thread(), c))
            for dc in dead:
                try:
                    dc.close()
                except Exception:
                    pass
        return c

    def close(self) -> None:
        """Close every thread's connection. Call after request threads are done."""
        with self._conns_lock:
            conns, self._conns = [c for _, c in self._conns], []
        for c in conns:
            try:
                c.close()
            except Exception:
                pass
        self._local = threading.local()

    # ---- config
    def get(self, key: str, default: str | None = None) -> str | None:
        r = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return r[0] if r else default

    def set(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) "
                              "DO UPDATE SET value = excluded.value", (key, value))

    def initialized(self) -> bool:
        return bool(self.get("owner_password") and self.get("totp_secret")
                    and self.get("public_url"))

    def init_owner(self, password: str, public_url: str, *,
                   allow_redirects: list[str] | None = None) -> str:
        """Set (or reset) the owner login and the public URL. Returns the new
        TOTP secret — shown once, for the owner's authenticator app."""
        if len(password) < 12:
            raise ValueError("owner password must be at least 12 characters")
        secret = new_totp_secret()
        self.set("owner_password", hash_password(password))
        self.set("totp_secret", secret)
        self.set("totp_last_step", "0")
        self.set("public_url", public_url.rstrip("/"))
        allow = list(DEFAULT_REDIRECT_ALLOW) + list(allow_redirects or [])
        self.set("redirect_allow", json.dumps(sorted(set(allow))))
        self._end_sign_ins()
        return secret

    def _end_sign_ins(self) -> None:
        """A new owner login ends what the old one approved: every browser
        sign-in's tokens, codes on their way, and the known devices. Computers'
        own tokens (`server token create`) are not sign-ins and keep working."""
        now = _now()
        with self.conn:
            self.conn.execute("UPDATE token SET revoked = ? WHERE revoked IS NULL AND "
                              "client_id IN (SELECT client_id FROM client "
                              "WHERE kind = 'oauth')", (now,))
            self.conn.execute("DELETE FROM code WHERE used IS NULL")
            self.conn.execute("UPDATE device SET revoked = ? WHERE revoked IS NULL", (now,))

    @property
    def public_url(self) -> str:
        return self.get("public_url", "") or ""

    def locked(self) -> bool:
        return self.get("locked") == "1"

    def set_locked(self, on: bool) -> None:
        self.set("locked", "1" if on else "0")

    # ---- owner login
    def check_owner(self, password: str, code: str, *, ip: str | None = None,
                    device: str | None = None, now: float | None = None) -> str | None:
        """Raise AuthError unless the password and a fresh TOTP code are right.

        Wrong logins are counted per source (`ip`), and a source that fails
        LOGIN_MAX_FAILS times is held with exponential backoff, so one
        stranger can never lock out anyone else. A global breaker holds every
        unknown source during a wide attack. A valid known-device cookie
        (`device`) or a trusted address passes both holds, but still needs the
        right password and code; a device has its own backoff. A TOTP code
        already used is refused (replay). Returns the known device's id, or
        None when the login came without a valid device cookie.

        The password is checked even when the source is held, so a held
        attempt takes as long as any other."""
        now = now if now is not None else _now()
        dev_id = self._device_valid(device, now)
        trusted = self.is_trusted(ip)
        if dev_id:
            key = f"device:{dev_id}"
        elif trusted:
            key = None
        else:
            key = source_key(ip) or "ip:?"
        held = None
        if key:
            r = self.conn.execute("SELECT locked_until FROM login_source WHERE key = ?",
                                  (key,)).fetchone()
            if r and now < r[0]:
                held = "locked_device" if dev_id else "locked_source"
        if held is None and not dev_id and not trusted and self.global_tripped(now):
            held = "locked_global"
        ok_pw = check_password(password or "", self.get("owner_password", "") or "")
        step_ok = None
        secret = self.get("totp_secret", "") or ""
        cur = int(now // 30)
        last = int(self.get("totp_last_step", "0") or 0)
        code = (code or "").strip().replace(" ", "")
        for step in (cur - 1, cur, cur + 1):
            if (secret and step > last and code.isascii()
                    and hmac.compare_digest(totp_at(secret, step), code)):
                step_ok = step
                break
        if held:
            self._record_fail(now, ip, key, held)
            raise AuthError("access_denied", "too many failed logins; try again later",
                            reason=held)
        if not ok_pw or step_ok is None:
            self._count_fail(now, ip, key)
            raise AuthError("access_denied", "wrong password or code",
                            reason="bad_credentials")
        with self.conn:
            if key:
                self.conn.execute("DELETE FROM login_source WHERE key = ?", (key,))
            if dev_id:
                self.conn.execute("UPDATE device SET last_used = ?, last_ip = ?, "
                                  "expires = ? WHERE device_id = ?",
                                  (now, ip, now + DEVICE_TTL, dev_id))
        self.set("totp_last_step", str(step_ok))
        return dev_id

    def _record_fail(self, now: float, ip: str | None, key: str | None,
                     reason: str) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO login_fail(t, ip, source, reason) "
                              "VALUES (?, ?, ?, ?)", (now, ip, key, reason))
            self.conn.execute("DELETE FROM login_fail WHERE t < ?", (now - LOGIN_FAIL_KEEP,))
            self.conn.execute("DELETE FROM login_fail WHERE rowid <= "
                              "(SELECT MAX(rowid) FROM login_fail) - ?",
                              (LOGIN_FAIL_MAX_ROWS,))

    def _count_fail(self, now: float, ip: str | None, key: str | None) -> None:
        """One wrong login: log it and, unless the source is trusted, advance
        its backoff. A source quiet for LOGIN_QUIET_RESET starts fresh."""
        self._record_fail(now, ip, key, "bad_credentials")
        if not key:
            return
        with self.conn:
            # read and write as one step: wrong logins that arrive together
            # must each count
            self.conn.execute("BEGIN IMMEDIATE")
            r = self.conn.execute("SELECT fails, strikes, last_fail FROM login_source "
                                  "WHERE key = ?", (key,)).fetchone()
            fails, strikes = (r[0], r[1]) if r and now - r[2] <= LOGIN_QUIET_RESET else (0, 0)
            fails += 1
            until = 0.0
            if fails >= LOGIN_MAX_FAILS:
                until = now + min(LOGIN_BACKOFF_MAX, LOGIN_BACKOFF_BASE * 2 ** min(strikes, 16))
                strikes, fails = strikes + 1, 0
            self.conn.execute(
                "INSERT INTO login_source(key, fails, strikes, locked_until, last_fail) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET fails = excluded.fails, "
                "strikes = excluded.strikes, last_fail = excluded.last_fail, "
                "locked_until = MAX(login_source.locked_until, excluded.locked_until)",
                (key, fails, strikes, until, now))
            self.conn.execute("DELETE FROM login_source WHERE locked_until < ? "
                              "AND last_fail < ?", (now, now - LOGIN_QUIET_RESET))

    def global_tripped(self, now: float | None = None) -> bool:
        """True during a wide attack: LOGIN_GLOBAL_FAILS wrong logins from at
        least LOGIN_GLOBAL_SOURCES sources inside LOGIN_GLOBAL_WINDOW (counted
        since the owner last cleared the login holds)."""
        n, srcs = self._global_counts(now if now is not None else _now())
        return n >= LOGIN_GLOBAL_FAILS and srcs >= LOGIN_GLOBAL_SOURCES

    def _global_counts(self, now: float) -> tuple[int, int]:
        since = max(now - LOGIN_GLOBAL_WINDOW, float(self.get("login_global_reset", "0") or 0))
        r = self.conn.execute("SELECT COUNT(*), COUNT(DISTINCT source) FROM login_fail "
                              "WHERE t > ? AND reason = 'bad_credentials' "
                              "AND source LIKE 'ip:%'", (since,)).fetchone()
        return int(r[0]), int(r[1])

    def clear_login_holds(self, ip: str | None = None) -> int:
        """Lift login holds: one source's (`ip`), or every source's plus the
        global breaker. The failure history stays for `server logins`.
        Returns how many sources were cleared."""
        with self.conn:
            if ip:
                key = source_key(ip)
                if key is None:
                    raise ValueError(f"not an IP address: {ip!r}")
                return self.conn.execute("DELETE FROM login_source WHERE key = ?",
                                         (key,)).rowcount
            n = self.conn.execute("DELETE FROM login_source").rowcount
        self.set("login_global_reset", str(_now()))
        return n

    def login_status(self, now: float | None = None, recent: int = 10) -> dict:
        """What the owner needs to see: sources held now, the global breaker,
        the latest refused logins, known devices and trusted sources."""
        now = now if now is not None else _now()
        held = [dict(r) for r in self.conn.execute(
            "SELECT key, strikes, locked_until, last_fail FROM login_source "
            "WHERE locked_until > ? ORDER BY locked_until DESC", (now,))]
        n, srcs = self._global_counts(now)
        last = [dict(r) for r in self.conn.execute(
            "SELECT t, ip, reason FROM login_fail ORDER BY t DESC, rowid DESC LIMIT ?",
            (recent,))]
        day = self.conn.execute("SELECT COUNT(*) FROM login_fail WHERE t > ?",
                                (now - 86400,)).fetchone()[0]
        return {"held": held, "global_fails": n, "global_sources": srcs,
                "global_tripped": n >= LOGIN_GLOBAL_FAILS and srcs >= LOGIN_GLOBAL_SOURCES,
                "refused_24h": day, "recent": last,
                "devices": len(self.devices()), "trusted": self.trusted_sources()}

    # ---- known devices
    def issue_device(self, ip: str | None = None, now: float | None = None) -> str:
        """A new known-device cookie value (shown to the browser once)."""
        now = now if now is not None else _now()
        did, secret = secrets.token_urlsafe(9), secrets.token_urlsafe(32)
        with self.conn:
            self.conn.execute("INSERT INTO device(device_id, secret_hash, created, expires, "
                              "last_used, last_ip) VALUES (?, ?, ?, ?, ?, ?)",
                              (did, _h(secret), now, now + DEVICE_TTL, now, ip))
        return f"{did}.{secret}"

    def _device_valid(self, cookie: str | None, now: float) -> str | None:
        if not cookie or "." not in cookie or len(cookie) > 200:
            return None
        did, _, secret = cookie.partition(".")
        r = self.conn.execute("SELECT secret_hash, expires, revoked FROM device "
                              "WHERE device_id = ?", (did,)).fetchone()
        if not r or r["revoked"] or r["expires"] < now:
            return None
        return did if hmac.compare_digest(r["secret_hash"], _h(secret)) else None

    def devices(self, include_revoked: bool = False) -> list[dict]:
        now = _now()
        q = "SELECT device_id, created, expires, last_used, last_ip, revoked FROM device"
        rows = [dict(r) for r in self.conn.execute(q + " ORDER BY created")]
        return rows if include_revoked else [
            r for r in rows if not r["revoked"] and r["expires"] >= now]

    def revoke_device(self, device_id: str | None = None) -> int:
        """Revoke one known device, or every one when `device_id` is None."""
        with self.conn:
            if device_id:
                return self.conn.execute("UPDATE device SET revoked = ? WHERE device_id = ? "
                                         "AND revoked IS NULL", (_now(), device_id)).rowcount
            return self.conn.execute("UPDATE device SET revoked = ? WHERE revoked IS NULL",
                                     (_now(),)).rowcount

    # ---- trusted sources
    def trusted_sources(self) -> list[str]:
        try:
            v = json.loads(self.get("login_trusted", "[]") or "[]")
        except ValueError:
            return []
        return [str(x) for x in v] if isinstance(v, list) else []

    def set_trusted_sources(self, nets: list[str]) -> list[str]:
        """Addresses or networks whose logins are never held (they still need
        the password and code, and still pass the per-IP rate limit)."""
        clean = sorted({str(ipaddress.ip_network(n.strip(), strict=False)) for n in nets})
        self.set("login_trusted", json.dumps(clean))
        return clean

    def is_trusted(self, ip: str | None) -> bool:
        if not ip:
            return False
        try:
            a = ipaddress.ip_address(ip.strip())
        except ValueError:
            return False
        if a.version == 6 and a.ipv4_mapped:
            a = a.ipv4_mapped
        for n in self.trusted_sources():
            try:
                if a in ipaddress.ip_network(n, strict=False):
                    return True
            except ValueError:
                continue
        return False

    # ---- clients
    def redirect_allowed(self, uri: str) -> bool:
        if not redirect_well_formed(uri):
            return False
        if uri.lower().startswith("http:"):
            return True                           # loopback, any port/path
        allow = json.loads(self.get("redirect_allow", "[]") or "[]")
        return uri in allow

    def redirect_allow(self) -> list[str]:
        try:
            v = json.loads(self.get("redirect_allow", "[]") or "[]")
        except ValueError:
            return []
        return [str(x) for x in v] if isinstance(v, list) else []

    def set_redirect_allow(self, add: list[str] = (), remove: list[str] = ()) -> list[str]:
        """Change the extra redirect URIs in place (the owner login and the
        authenticator secret are untouched, unlike `server init`)."""
        for u in add:
            parts = urlsplit(u)
            if (parts.scheme != "https" or not parts.hostname or parts.fragment
                    or not redirect_well_formed(u)):
                raise ValueError(f"a redirect URI must be https with a host and no "
                                 f"#fragment (loopback is always allowed): {u!r}")
        cur = (set(self.redirect_allow()) | set(add)) - set(remove)
        out = sorted(cur)
        self.set("redirect_allow", json.dumps(out))
        return out

    def register(self, meta: dict) -> dict:
        """RFC 7591 registration of a public client. Grants nothing by itself."""
        uris = meta.get("redirect_uris")
        if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
            raise AuthError("invalid_redirect_uri", "redirect_uris is required")
        bad = [u for u in uris if not self.redirect_allowed(u)]
        if bad:
            raise AuthError("invalid_redirect_uri",
                            f"redirect URI not allowed on this server: {bad[0]}")
        method = meta.get("token_endpoint_auth_method", "none")
        if method != "none":
            raise AuthError("invalid_client_metadata",
                            "only public clients (token_endpoint_auth_method=none)")
        self._expire_unapproved()
        cid = "c_" + secrets.token_urlsafe(18)
        name = str(meta.get("client_name") or "unnamed client")[:80]
        now = _now()
        with self.conn:
            self.conn.execute(
                "INSERT INTO client(client_id, kind, client_name, redirect_uris, created) "
                "VALUES (?, 'oauth', ?, ?, ?)", (cid, name, json.dumps(uris), now))
        return {"client_id": cid, "client_id_issued_at": int(now),
                "client_name": name, "redirect_uris": uris,
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"]}

    def _expire_unapproved(self) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM client WHERE kind = 'oauth' AND approved IS NULL "
                              "AND created < ?", (_now() - UNAPPROVED_CLIENT_TTL,))

    def client(self, client_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM client WHERE client_id = ?",
                                 (client_id,)).fetchone()

    def clients(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT c.*, EXISTS (SELECT 1 FROM assistant a WHERE a.client_id = c.client_id) "
            "AS assistant FROM client c ORDER BY c.created")]

    def note_inbox(self, client_id: str, store: str, box: dict | None) -> None:
        """Remember the inbox a store just synced with, or that it has none."""
        with self.conn as c:
            if box:
                c.execute("INSERT INTO inbox(client_id, store, box, seen) "
                          "VALUES (?, ?, ?, ?) ON CONFLICT(client_id, store) DO UPDATE "
                          "SET box = excluded.box, seen = excluded.seen",
                          (client_id, store, json.dumps(box), _now()))
                c.execute("DELETE FROM inbox WHERE client_id = ? AND store NOT IN "
                          "(SELECT store FROM inbox WHERE client_id = ? "
                          "ORDER BY seen DESC, rowid DESC LIMIT ?)",
                          (client_id, client_id, INBOX_STORES_MAX))
            else:
                c.execute("DELETE FROM inbox WHERE client_id = ? AND store = ?",
                          (client_id, store))

    def inboxes(self) -> list[dict]:
        """[{name, client_id, topics, from, seen}] of every computer that still
        has access. Every client reads this list, so it holds only what a
        computer's own token asked for, in the shape an inbox has."""
        from .sync import clean_inbox
        out = []
        for r in self.conn.execute(
                "SELECT i.box, i.seen, c.client_id, c.client_name, c.display_name "
                "FROM inbox i JOIN client c ON c.client_id = i.client_id "
                "WHERE c.approved IS NOT NULL AND c.revoked IS NULL AND c.kind = 'static' "
                "ORDER BY 5, 4, i.store"):
            try:
                box = clean_inbox(json.loads(r["box"]), strict=True)
            except ValueError:                    # kept before the shape was checked
                continue
            if box:
                out.append({"name": r["display_name"] or r["client_name"] or r["client_id"],
                            "client_id": r["client_id"], "seen": r["seen"], **box})
        return out

    def find_client(self, ref: str) -> sqlite3.Row | None:
        """By client_id, or by the owner-given name (unique among live ones)."""
        r = self.client(ref)
        if r:
            return r
        rows = self.conn.execute("SELECT * FROM client WHERE display_name = ? "
                                 "AND revoked IS NULL", (ref,)).fetchall()
        return rows[0] if len(rows) == 1 else None

    def revoke_client(self, client_id: str) -> None:
        now = _now()
        with self.conn:
            self.conn.execute("UPDATE client SET revoked = ? WHERE client_id = ?",
                              (now, client_id))
            self.conn.execute("UPDATE token SET revoked = ? WHERE client_id = ? "
                              "AND revoked IS NULL", (now, client_id))

    def _name_taken(self, name: str, client_id: str) -> bool:
        return bool(self.conn.execute(
            "SELECT 1 FROM client WHERE display_name = ? AND client_id <> ? "
            "AND revoked IS NULL", (name, client_id)).fetchone())

    # ---- authorization code flow
    def validate_authorize(self, q: dict) -> sqlite3.Row:
        """Checks that must pass BEFORE anything is shown or redirected. A bad
        client or redirect URI is shown to the owner, never redirected to."""
        c = self.client(q.get("client_id", ""))
        if not c or c["revoked"]:
            raise AuthError("invalid_client", "unknown or revoked client")
        if q.get("redirect_uri") not in json.loads(c["redirect_uris"] or "[]"):
            raise AuthError("invalid_request", "redirect_uri does not match registration")
        if not redirect_well_formed(q["redirect_uri"]):     # registered before this check
            raise AuthError("invalid_request", "redirect_uri is not a plain address")
        return c

    def check_authorize_params(self, q: dict) -> str:
        """The errors that CAN be redirected back to the client. Returns scope."""
        if q.get("response_type") != "code":
            raise AuthError("unsupported_response_type")
        if q.get("code_challenge_method") != "S256" or not q.get("code_challenge"):
            raise AuthError("invalid_request", "PKCE with S256 is required")
        res = q.get("resource")
        if res and res.rstrip("/") not in self.resource_ids():
            raise AuthError("invalid_target", "unknown resource")
        scope = set((q.get("scope") or DEFAULT_SCOPE).split())
        if not scope <= set(SCOPES):
            raise AuthError("invalid_scope")
        return " ".join(s for s in SCOPES if s in scope)

    def resource_ids(self) -> set[str]:
        base = self.public_url
        return {base, base + "/mcp"}

    def approve(self, client_id: str, name: str, q: dict, scope: str) -> str:
        """Owner consented: name the client, issue a single-use code."""
        name = (name or "").strip()[:60]
        if not name:
            raise AuthError("invalid_request", "give this client a name")
        if self._name_taken(name, client_id):
            raise AuthError("invalid_request", f"the name {name!r} is already in use")
        code = secrets.token_urlsafe(32)
        now = _now()
        with self.conn:
            self.conn.execute("UPDATE client SET display_name = ?, approved = "
                              "coalesce(approved, ?), scope = ? WHERE client_id = ?",
                              (name, now, scope, client_id))
            self.conn.execute(
                "INSERT INTO code(code_hash, client_id, redirect_uri, challenge, scope, "
                "resource, expires) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (_h(code), client_id, q["redirect_uri"], q["code_challenge"], scope,
                 (q.get("resource") or "").rstrip("/") or None, now + CODE_TTL))
        return code

    def exchange_code(self, form: dict) -> dict:
        code = form.get("code", "")
        row = self.conn.execute("SELECT * FROM code WHERE code_hash = ?",
                                (_h(code),)).fetchone()
        now = _now()
        if not row or row["expires"] < now:
            raise AuthError("invalid_grant", "unknown or expired code")
        if row["used"]:
            # A code used twice: revoke everything issued from it (RFC 6749 4.1.2).
            self._revoke_grant(self._grant_for_code(row["code_hash"]))
            raise AuthError("invalid_grant", "code already used")
        if form.get("client_id") != row["client_id"]:
            raise AuthError("invalid_grant", "code was issued to another client")
        if form.get("redirect_uri") != row["redirect_uri"]:
            raise AuthError("invalid_grant", "redirect_uri mismatch")
        verifier = form.get("code_verifier", "")
        want = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()
                                        ).decode().rstrip("=")
        if not verifier or not hmac.compare_digest(want, row["challenge"]):
            raise AuthError("invalid_grant", "PKCE verification failed")
        res = (form.get("resource") or "").rstrip("/")
        if res and row["resource"] and res != row["resource"]:
            raise AuthError("invalid_target", "resource mismatch")
        c = self.client(row["client_id"])
        if not c or c["revoked"]:
            raise AuthError("invalid_client", "client revoked")
        grant = "g_" + secrets.token_urlsafe(12)
        with self.conn:
            # Claim the code atomically: of two concurrent exchanges only one
            # flips `used` from NULL; the other is treated as a replay.
            won = self.conn.execute("UPDATE code SET used = ? WHERE code_hash = ? "
                                    "AND used IS NULL", (now, row["code_hash"])).rowcount
            if won:
                self.set_meta_txn(f"code_grant:{row['code_hash']}", grant)
                # Issue inside the claim's transaction: a replay that loses the
                # claim revokes the grant, and must find these tokens there.
                return self._issue(row["client_id"], grant, row["scope"])
        self._revoke_grant(self._grant_for_code(row["code_hash"]))
        raise AuthError("invalid_grant", "code already used")

    def set_meta_txn(self, key: str, value: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                          (key, value))

    def _grant_for_code(self, code_hash: str) -> str | None:
        return self.get(f"code_grant:{code_hash}")

    def _issue(self, client_id: str, grant: str, scope: str, *,
               refresh: bool = True) -> dict:
        now = _now()
        access = secrets.token_urlsafe(32)
        rows = [(_h(access), "access", client_id, grant, scope, now, now + ACCESS_TTL)]
        out = {"access_token": access, "token_type": "Bearer",
               "expires_in": ACCESS_TTL, "scope": scope}
        if refresh:
            rt = secrets.token_urlsafe(32)
            rows.append((_h(rt), "refresh", client_id, grant, scope, now, now + REFRESH_TTL))
            out["refresh_token"] = rt
        with self.conn:
            self.conn.executemany(
                "INSERT INTO token(token_hash, kind, client_id, grant_id, scope, created, "
                "expires) VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        return out

    def refresh(self, form: dict) -> dict:
        row = self.conn.execute("SELECT * FROM token WHERE token_hash = ? AND kind = "
                                "'refresh'", (_h(form.get("refresh_token", "")),)).fetchone()
        now = _now()
        if not row or row["revoked"] or (row["expires"] and row["expires"] < now):
            raise AuthError("invalid_grant", "unknown, expired or revoked refresh token")
        if form.get("client_id") and form["client_id"] != row["client_id"]:
            raise AuthError("invalid_grant", "token was issued to another client")
        if row["used"]:
            self._revoke_grant(row["grant_id"])    # reuse = theft: kill the grant
            raise AuthError("invalid_grant", "refresh token reused; grant revoked")
        c = self.client(row["client_id"])
        if not c or c["revoked"]:
            raise AuthError("invalid_client", "client revoked")
        scope = row["scope"]
        if form.get("scope"):
            want = set(form["scope"].split())
            if not want <= set(scope.split()):
                raise AuthError("invalid_scope", "cannot widen scope on refresh")
            scope = " ".join(s for s in SCOPES if s in want)
        with self.conn:
            won = self.conn.execute("UPDATE token SET used = ? WHERE token_hash = ? "
                                    "AND used IS NULL AND revoked IS NULL",
                                    (now, row["token_hash"])).rowcount
            if won:                                # one transaction, as for a code
                return self._issue(row["client_id"], row["grant_id"], scope)
        self._revoke_grant(row["grant_id"])        # raced a second use: same as reuse
        raise AuthError("invalid_grant", "refresh token reused; grant revoked")

    def _revoke_grant(self, grant: str | None) -> None:
        if not grant:
            return
        with self.conn:
            self.conn.execute("UPDATE token SET revoked = ? WHERE grant_id = ? "
                              "AND revoked IS NULL", (_now(), grant))

    def revoke_token(self, token: str) -> None:
        """RFC 7009: revoking a refresh token revokes its grant; an access
        token only itself. Unknown tokens are silently fine."""
        row = self.conn.execute("SELECT * FROM token WHERE token_hash = ?",
                                (_h(token),)).fetchone()
        if not row:
            return
        if row["kind"] == "refresh":
            self._revoke_grant(row["grant_id"])
        else:
            with self.conn:
                self.conn.execute("UPDATE token SET revoked = ? WHERE token_hash = ?",
                                  (_now(), row["token_hash"]))

    # ---- static tokens
    def create_static(self, name: str, scope: str = DEFAULT_SCOPE, *,
                      assistant: bool = False) -> tuple[str, str]:
        """A hand-configured client and its long-lived bearer token. Returns
        (client_id, token); the token is shown once and stored only hashed.

        `assistant`: the token is an AI assistant's own. Its notes reach the
        computers' inboxes with no introduction, because the token says who it
        is; in return it can't sync a store or report saves as a computer does."""
        name = name.strip()[:60]
        if not name:
            raise ValueError("a static client needs a name")
        if self._name_taken(name, ""):
            raise ValueError(f"the name {name!r} is already in use")
        if not set(scope.split()) <= set(SCOPES):
            raise ValueError(f"scope must be drawn from {' '.join(SCOPES)}")
        if assistant and ("owner-admin" in scope.split()
                          or "memory.write" not in scope.split()):
            raise ValueError("an assistant's token needs memory.write and can't have "
                             "owner-admin")
        cid = "s_" + secrets.token_urlsafe(12)
        tok = "fdb_" + secrets.token_urlsafe(32)
        now = _now()
        with self.conn:
            self.conn.execute(
                "INSERT INTO client(client_id, kind, client_name, display_name, scope, "
                "created, approved) VALUES (?, 'static', ?, ?, ?, ?, ?)",
                (cid, name, name, scope, now, now))
            self.conn.execute(
                "INSERT INTO token(token_hash, kind, client_id, grant_id, scope, created, "
                "expires) VALUES (?, 'access', ?, ?, ?, ?, NULL)",
                (_h(tok), cid, "static:" + cid, scope, now))
            if assistant:
                self.conn.execute("INSERT INTO assistant(client_id, created) VALUES (?, ?)",
                                  (cid, now))
        return cid, tok

    # ---- resource-server side
    def authenticate(self, bearer: str, ip: str | None = None) -> Principal:
        if self.locked():
            raise AuthError("invalid_token", "server is locked by its owner")
        row = self.conn.execute(
            "SELECT t.*, c.display_name, c.kind AS ckind, c.revoked AS crevoked, "
            "EXISTS (SELECT 1 FROM assistant a WHERE a.client_id = t.client_id) AS assistant "
            "FROM token t JOIN client c ON c.client_id = t.client_id "
            "WHERE t.token_hash = ? AND t.kind = 'access'", (_h(bearer),)).fetchone()
        now = _now()
        if (not row or row["revoked"] or row["crevoked"]
                or (row["expires"] is not None and row["expires"] < now)):
            raise AuthError("invalid_token", "missing, expired or revoked token")
        # on every request, and only a note: a sync should not wait for the disk for it
        with without_disk_wait(self.conn), self.conn:
            self.conn.execute("UPDATE client SET last_seen = ?, last_ip = ?, "
                              "calls = calls + 1 WHERE client_id = ?",
                              (now, ip, row["client_id"]))
        return Principal(row["client_id"], row["display_name"] or row["client_id"],
                         frozenset(row["scope"].split()), row["ckind"],
                         bool(row["assistant"]))

    # ---- saves that computers report
    def add_claim(self, client_id: str, fingerprint: str, session: str | None) -> None:
        now = _now()
        with self.conn as c:
            c.execute("DELETE FROM claim WHERE created < ?", (now - CLAIM_TTL,))
            c.execute("INSERT INTO claim(fingerprint, client_id, session, created) "
                      "VALUES (?, ?, ?, ?)", (fingerprint, client_id, session, now))
            c.execute("DELETE FROM claim WHERE client_id = ? AND id NOT IN (SELECT id FROM "
                      "claim WHERE client_id = ? ORDER BY id DESC LIMIT ?)",
                      (client_id, client_id, CLAIM_MAX))

    def take_claim(self, fingerprint: str) -> dict | None:
        """The computer that reported this save, if one did. Uses the report up."""
        with self.conn as c:
            c.execute("BEGIN IMMEDIATE")
            r = c.execute(
                "SELECT k.id, k.client_id, k.session, c.display_name FROM claim k "
                "JOIN client c ON c.client_id = k.client_id WHERE k.fingerprint = ? "
                "AND k.created >= ? AND c.revoked IS NULL ORDER BY k.id LIMIT 1",
                (fingerprint, _now() - CLAIM_TTL)).fetchone()
            if r is None:
                return None
            c.execute("DELETE FROM claim WHERE id = ?", (r["id"],))
        return {"claimed_id": r["client_id"], "claimed_session": r["session"],
                "claimed_by": r["display_name"] or r["client_id"]}

    # ---- senders the owner introduces
    def introduce(self, name: str) -> str:
        """A one-time code that makes whoever redeems it the sender `name`."""
        name = (name or "").strip()[:60]
        if not name:
            raise ValueError("an introduction needs a name")
        # no look-alike characters: a person may have to type it
        raw = "".join(secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789") for _ in range(12))
        now = _now()
        with self.conn as c:
            c.execute("DELETE FROM introduction WHERE name = ? OR expires < ?", (name, now))
            c.execute("INSERT INTO introduction(code_hash, name, expires) VALUES (?, ?, ?)",
                      (_h(raw), name, now + INTRO_TTL))
        return "-".join(raw[i:i + 4] for i in (0, 4, 8))

    def redeem(self, code: str, client_id: str) -> dict:
        """Turn a code into a sender and its pass. A new introduction under the
        same name replaces the old one. Whether ONLY introduced senders' notes
        are delivered is the owner's own switch (`set_introduced_only`): a code
        being used never changes it."""
        raw = "".join(ch for ch in str(code).upper() if ch.isalnum())
        now, pw = _now(), PASS_PREFIX + secrets.token_urlsafe(24)
        with self.conn as c:
            c.execute("BEGIN IMMEDIATE")
            r = c.execute("SELECT name FROM introduction WHERE code_hash = ? "
                          "AND used IS NULL AND expires >= ?", (_h(raw), now)).fetchone()
            if r is None:
                raise AuthError("access_denied", "unknown, used or expired code")
            c.execute("UPDATE introduction SET used = ? WHERE code_hash = ?", (now, _h(raw)))
            c.execute("UPDATE sender SET ended = ?, ended_why = 'replaced' "
                      "WHERE name = ? AND ended IS NULL", (now, r["name"]))
            c.execute("INSERT INTO sender(sender_id, name, client_id, pass_hash, created, "
                      "last_used) VALUES (?, ?, ?, ?, ?, ?)",
                      ("p_" + secrets.token_urlsafe(9), r["name"], client_id, _h(pw), now, now))
        return {"name": r["name"], "pass": pw}

    def check_pass(self, value, client_id: str) -> dict | None:
        """The sender a pass belongs to, on the login it was given to. None for
        one that is unknown, ended, or unused for SENDER_IDLE."""
        value = value.strip() if isinstance(value, str) else ""     # pasted with a space
        if not value or not value.isascii():
            return None                     # every pass we give out is plain ASCII
        now = _now()
        r = self.conn.execute(
            "SELECT sender_id, name FROM sender WHERE pass_hash = ? AND client_id = ? "
            "AND ended IS NULL AND last_used >= ?",
            (_h(value.strip()), client_id, now - SENDER_IDLE)).fetchone()
        return {"sender_id": r["sender_id"], "sender": r["name"]} if r else None

    def note_sender(self, sender_id: str, *, conflict: bool) -> None:
        """A save carried this sender's pass. One that a computer also claimed is
        counted, and doesn't keep the pass alive."""
        with self.conn as c:
            if conflict:
                c.execute("UPDATE sender SET conflicts = conflicts + 1, last_conflict = ? "
                          "WHERE sender_id = ?", (_now(), sender_id))
            else:
                c.execute("UPDATE sender SET notes = notes + 1, last_used = ? "
                          "WHERE sender_id = ?", (_now(), sender_id))

    def introduced_only(self) -> bool:
        """Off unless the owner turned it on, and it stays on when a sender
        lapses: an expired pass must not open the inboxes to everyone."""
        return self.get("introduced_only") == "1"

    def set_introduced_only(self, on: bool) -> None:
        self.set("introduced_only", "1" if on else "0")

    def senders(self) -> list[dict]:
        now = _now()
        return [{**dict(r), "state": ("ended" if r["ended_why"] == "owner" else "replaced")
                 if r["ended"] else
                 "lapsed" if r["last_used"] < now - SENDER_IDLE else "active"}
                for r in self.conn.execute(
                    "SELECT sender_id, name, client_id, created, last_used, notes, conflicts, "
                    "last_conflict, ended, ended_why FROM sender ORDER BY created")]

    def end_sender(self, ref: str) -> int:
        """Stop a sender (by name or id) now. Its undelivered notes stop too."""
        with self.conn as c:
            return c.execute("UPDATE sender SET ended = ?, ended_why = 'owner' WHERE "
                             "(name = ? OR sender_id = ?) AND ended IS NULL",
                             (_now(), ref, ref)).rowcount

    def blocked_senders(self) -> set:
        """Whose undelivered notes no longer go out: senders the owner ended, and
        assistants whose token was revoked. Ids of the two never collide (p_, s_)."""
        return {r[0] for r in self.conn.execute(
            "SELECT sender_id FROM sender WHERE ended_why = 'owner' UNION "
            "SELECT a.client_id FROM assistant a JOIN client c ON c.client_id = a.client_id "
            "WHERE c.revoked IS NOT NULL")}
