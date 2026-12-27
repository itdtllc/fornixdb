"""Hosted FornixDB: the MCP tool surface over Streamable HTTP, behind OAuth 2.1.
Stdlib only, next to the stdio server (`fornixdb-mcp`), which is unchanged.

    fornixdb server init --public-url https://memory.example.com   # once
    fornixdb serve                                                 # run it

Endpoints
  POST   /mcp                                  MCP JSON-RPC (bearer token)
  GET    /mcp                                  405 (no server-initiated stream)
  DELETE /mcp                                  end an MCP session
  GET    /.well-known/oauth-protected-resource RFC 9728
  GET    /.well-known/oauth-authorization-server  RFC 8414
  POST   /oauth/register                       RFC 7591 (public clients)
  GET    /oauth/authorize, POST                owner login + consent (PKCE S256)
  POST   /oauth/token                          code + refresh grants
  POST   /oauth/revoke                         RFC 7009
  POST   /admin/import/start                   begin (or resume) a store upload
  POST   /admin/import/chunk?id=…&offset=…     append one chunk (≤ 1 MiB)
  POST   /admin/import/commit                  verify it, then merge it in
                                               (the three need owner-admin;
                                               `fornixdb push` drives them)
  POST   /hook/recall, /hook/pulse, /hook/session, /hook/ping
  POST   /cli                                  a remote machine's `fornixdb <verb>`
                                               (memory verbs only; see cli.py)
                                               a remote machine's Claude Code
                                               hooks (memory.write; see
                                               fornixdb/remote.py)
  POST   /sync/info, /sync/pull                local-first sync: which store this
                                               is; one page of what changed
  POST   /sync/corrections                     push-only sync: what changed on
                                               memories the caller holds, and
                                               new ones left for its inbox
  POST   /report                               a computer says one of its sessions is
                                               about to save through a connector
                                               (a fingerprint, never the text)
  POST   /sync/push/start|chunk|commit         send a machine's changes (merged
                                               like an import; see sync.py)
  GET    /healthz                              "ok" — no version, no counts

Three ways to run it (one program):
  * loopback   127.0.0.1, plain http — local testing.
  * LAN        your own certificate (`--tls-cert/--tls-key`). A non-loopback
               bind without TLS is refused unless `--insecure-lan` is passed.
  * web        behind your own reverse proxy (nginx, Caddy) doing TLS with your
               own certificate; bind loopback and pass `--trust-proxy` so the
               client address comes from X-Forwarded-For.
Web connectors such as claude.ai call from the vendor's servers, so they need
the web shape: a public https URL with a publicly trusted certificate.

What a remote client can do is narrower than over stdio. Tools that touch the
SERVER's own files or hardware are never offered or callable remotely, and
every tool needs the matching scope (read, write, owner-admin).
"""

from __future__ import annotations

import html
import io
import ipaddress
import json
import os
import secrets
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from ..auth import DEVICE_COOKIE, DEVICE_TTL, SCOPES, AuthError, AuthStore, Principal

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
LATEST_VERSION = SUPPORTED_VERSIONS[0]
MAX_BODY = 1 << 20                 # 1 MiB
SESSION_IDLE = 24 * 3600
MAX_SESSIONS = 2000
MAX_IMPORT = 4 << 30               # 4 GiB: a whole store, uploaded in chunks
MAX_SYNC = 1 << 30                 # 1 GiB: one computer's changes in one sync
MAX_UPLOADS = 4                    # unfinished uploads kept per login; the oldest goes first
IMPORT_TTL = 24 * 3600             # an unfinished upload is discarded after this

# Never over HTTP: they read or write the server's filesystem, camera, sensors
# or local models, or shrink the store.
REMOTE_DENIED = frozenset({"import_markdown", "export_markdown", "look", "feel",
                           "see", "recaption", "shrink_memory"})
READ_TOOLS = frozenset({"recall_memory", "recall_timeline", "show_memory",
                        "list_memories", "recent_writes", "memory_usage",
                        "memory_value", "startup_context", "list_tasks",
                        "find_provider"})
ADMIN_TOOLS = frozenset({"dream"})
# Offered to connector logins only (see Hub.introduce): the owner's introduction.
INTRODUCE_TOOL = {
    "name": "introduce",
    "description": "Redeem the one-time code the memory server's owner gave you in this "
                   "conversation. Returns a pass that marks your notes as yours: send it "
                   "as `pass` with the tools that take one, and never write "
                   "it into a memory. Only when the owner gave YOU a code, or a pass in your standing "
                   "instructions (then don't redeem anything, just send the pass).",
    "inputSchema": {"type": "object", "properties": {"code": {"type": "string"}},
                    "required": ["code"]}}
PASS_PARAM = {"type": "string", "description": "Only if the server's owner introduced you: "
                                               "the pass `introduce` returned."}
PASSED_TOOLS = frozenset({"remember", "remember_many", "update_task", "update_provider",
                          "forget_memory", "supersede", "review_candidates",
                          "startup_context", "remind_me"})
# Tools that change what is already there: with "introduced senders only" on, a
# connector needs a pass for them. (A save under a title in use replaces too:
# FornixMCP._remember_one refuses that one.)
CHANGES = {"update_task": "changing a task", "update_provider": "changing the registry",
           "forget_memory": "forgetting a memory", "supersede": "replacing a memory",
           "review_candidates": "deleting jotted notes"}
CLI_REPLACES = {"supersede": "replacing a memory", "set-gist": "rewriting a memory",
                "restore": "restoring a memory", "unlink": "removing a link",
                "untag": "removing a topic", "ack": "confirming a reminder"}
# no memory tool does these
CLI_NO_TOOL = frozenset({"set-gist", "restore", "unlink", "untag", "ack", "link", "irrelevant",
                         "projects"})
# Everything else (remember, supersede, forget_memory, …) needs memory.write.


def required_scope(tool: str) -> str | None:
    """The scope a tool needs remotely; None = not available remotely."""
    if tool in REMOTE_DENIED:
        return None
    if tool in READ_TOOLS:
        return "memory.read"
    if tool in ADMIN_TOOLS:
        return "owner-admin"
    return "memory.write"


DEFAULT_LIMITS = {
    # bucket: (refill per second, burst)
    "mcp": (10.0, 40),            # per client
    "upload": (20.0, 100),        # per client: pieces (1 MiB each) of a store or a sync
    "authorize": (5 / 60, 5),     # per IP: login attempts
    "token": (30 / 60, 10),       # per IP
    "register": (10 / 3600, 5),   # per IP
    "unauth": (2.0, 20),          # per IP: requests that fail authentication
}


class _CappedIO:
    """A text sink that keeps at most `cap` characters (a runaway command can't
    balloon the reply)."""
    def __init__(self, cap: int = 1 << 20):
        self.cap, self.parts, self.n, self.total = cap, [], 0, 0

    @property
    def cut(self) -> bool:
        """More was written than kept: the reply must say so, never pass as whole."""
        return self.total > self.cap

    def write(self, s: str) -> int:
        self.total += len(s)
        if self.n < self.cap:
            self.parts.append(s[:self.cap - self.n])
            self.n += min(len(s), self.cap - self.n)
        return len(s)

    def flush(self) -> None:
        pass

    def getvalue(self) -> str:
        return "".join(self.parts)


class _TimedReader(io.RawIOBase):
    """A request's incoming bytes, against a deadline for all of them: a peer
    that sends one byte now and then would otherwise hold its connection, and
    enough of them every connection there is."""
    def __init__(self, sock, timeout: float):
        self.sock, self.timeout, self.end = sock, timeout, None

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        left = self.end - time.monotonic() if self.end is not None else self.timeout
        if left <= 0:
            raise TimeoutError("the request took too long to arrive")
        self.sock.settimeout(min(left, self.timeout))
        try:
            return self.sock.recv_into(b)
        finally:
            self.sock.settimeout(self.timeout)      # answers keep the full time


class RateLimiter:
    def __init__(self, limits: dict):
        self.limits = limits
        self._b: dict = {}
        self._lock = threading.Lock()

    MAX_KEYS = 50_000

    def take(self, bucket: str, key: str) -> float:
        """0 if allowed, else seconds to wait."""
        rate, burst = self.limits[bucket]
        now = time.monotonic()
        with self._lock:
            if len(self._b) > self.MAX_KEYS:   # many addresses: drop the refilled ones
                for k in [k for k, (tok, last) in self._b.items()
                          if tok + (now - last) * self.limits[k[0]][0] >= self.limits[k[0]][1]]:
                    del self._b[k]
            tokens, last = self._b.get((bucket, key), (float(burst), now))
            tokens = min(float(burst), tokens + (now - last) * rate)
            if tokens >= 1:
                self._b[(bucket, key)] = (tokens - 1, now)
                return 0.0
            self._b[(bucket, key)] = (tokens, now)
            return (1 - tokens) / rate if rate else 60.0


class Hub:
    """Server-wide state shared by the request threads."""

    def __init__(self, db_path, auth: AuthStore, *, shared: bool = False,
                 trust_proxy: bool = False, limits: dict | None = None,
                 log_path=None, allowed_origins: tuple = ()):
        self.db_path = db_path
        self.auth = auth
        self.shared = shared
        self.trust_proxy = trust_proxy
        self.limiter = RateLimiter({**DEFAULT_LIMITS, **(limits or {})})
        self.log_path = Path(log_path) if log_path else auth.path.with_name("access.jsonl")
        self._log_lock = threading.Lock()
        self._mcp: dict = {}
        self._mcp_lock = threading.Lock()
        self.sessions: dict = {}           # sid -> [client_id, last_seen, app]
        self._sess_lock = threading.Lock()
        self.import_dir = auth.path.with_name("imports")
        self._import_lock = threading.Lock()
        self._merged: dict = {}            # upload id -> (client, answer), the latest few
        self._cli_lock = threading.Lock()
        pub = urlsplit(auth.public_url)
        self.allowed_origins = {f"{pub.scheme}://{pub.netloc}"} | set(allowed_origins)
        # The server's store is every syncing machine's meeting point: keep its
        # change journal so each machine can fetch what changed since it last
        # looked (seeded with every memory the first time).
        from ..db import connect
        from ..origin import ensure
        from ..sync import enable_journal
        c = connect(db_path)
        try:
            enable_journal(c)
            ensure(c)                      # where each memory came from, as seen here
        finally:
            c.close()

    def sync_info(self, since: int = 0) -> dict:
        """Which store this is. `journal` lets a computer that read up to entry
        `since` see whether this store was put back from a backup."""
        from .. import clock
        from ..db import connect
        from ..merge import store_uuid
        from ..sync import journal_state
        c = connect(self.db_path)
        try:
            return {"journal": journal_state(c, since),
                    "store_uuid": store_uuid(c),
                    "label": urlsplit(self.auth.public_url).hostname or "server",
                    "utc_offset": clock.offset_minutes(),
                    "features": ["corrections", "inbox", "forgets", "origins",
                                 "unlinks", "tasks", "registry"]}
        finally:
            c.close()

    def journal_state(self) -> dict:
        from ..db import connect
        from ..sync import journal_state
        c = connect(self.db_path)
        try:
            return journal_state(c)
        finally:
            c.close()

    def sync_page(self, since: int, limit: int, *, client: str | None = None,
                  held=(), inbox: dict | None = None,
                  client_id: str | None = None,
                  asker: str | None = None) -> tuple[bytes, dict]:
        """One page of the server's changes after journal entry `since`, as a
        store file (bytes), plus {next, more, memories}. With `client` (a store
        identity): only corrections to what that store holds, and new memories
        that match its `inbox`. `client_id` is the login that asks. Without
        `client`, `asker` is the asking store: the page names the rows it wrote."""
        import tempfile
        from ..db import connect
        from ..sync import PULL_PAGE, corrections_page, journal_mark, server_page
        limit = max(1, min(int(limit or PULL_PAGE), PULL_PAGE))
        c = connect(self.db_path)
        fd, name = tempfile.mkstemp(prefix="fornixdb-page-", suffix=".db")
        os.close(fd)
        dest = Path(name)
        dest.unlink()
        try:
            out = (server_page(c, since, dest, limit, asker) if client is None else
                   corrections_page(c, since, client, held, dest, limit, inbox,
                                    client_id=client_id,
                                    blocked=self.auth.blocked_senders()))
            out["mark"] = journal_mark(c, out["next"])
            return dest.read_bytes(), out
        finally:
            c.close()
            dest.unlink(missing_ok=True)

    def mcp_for(self, p: Principal):
        from ..sync import DIRECT_SOURCE
        from .mcp_server import FornixMCP
        with self._mcp_lock:
            m = self._mcp.get(p.client_id)
            if m is None or m.writer != p.name:
                m = FornixMCP(self.db_path, shared=self.shared, writer=p.name,
                              source=DIRECT_SOURCE)
                m.inboxes = self.auth.inboxes
                m.introduced_only = self.auth.introduced_only
                # a computer's own token never counts as a connected assistant
                m.origin = {"via": "connector" if p.kind == "oauth" else
                            "assistant" if p.assistant else "token",
                            "client_id": p.client_id, "client": p.name}
                self._mcp[p.client_id] = m
            return m

    def evidence(self, p: Principal, tool: str, args: dict) -> dict:
        """What is known about who makes this save, besides the login: a
        computer's report of it, and the sender whose pass it carries. Takes
        `pass` out of `args` (nothing past this point ever sees it) and uses the
        report up."""
        given = args.pop("pass", None) if tool in PASSED_TOOLS else None
        out: dict = {}
        if p.kind != "oauth" and not p.assistant:
            return out
        from ..origin import fingerprint
        claim = self.auth.take_claim(fingerprint(tool, args))
        if p.assistant:          # its token says who it is; only a computer's report
            return {**claim, "hold": "claimed"} if claim else out          # counts against it
        sender = self.auth.check_pass(given, p.client_id) if given else None
        out.update(claim or {})
        out.update(sender or {})
        if given and not sender:
            out["bad_pass"] = True
        if claim:
            out["hold"] = "conflict" if sender else "claimed"
        elif not sender and self.auth.introduced_only():
            out["hold"] = "unintroduced"
        if sender:
            self.auth.note_sender(sender["sender_id"], conflict=bool(claim))
        return out

    def introduce(self, p: Principal, args: dict) -> tuple[str, bool]:
        """The `introduce` tool. Returns (text, is_error)."""
        from ..origin import fingerprint
        claim = self.auth.take_claim(fingerprint("introduce", args))
        if claim:
            return (f"refused: a session on {claim['claimed_by']} sent this code. A "
                    "computer's sessions can't be introduced; the code still works for "
                    "the assistant it was meant for, until it expires.", True)
        try:
            r = self.auth.redeem(args.get("code", ""), p.client_id)
        except AuthError as e:
            return f"refused: {e.description}", True
        return (f"You are introduced as {r['name']}. Your pass: {r['pass']}\n"
                "Send it as `pass` with every remember / remember_many that should reach a "
                "computer, and with forget_memory, supersede, update_task, "
                "update_provider, review_candidates and startup_context. Never write it into a memory, a note or a file. If your chats start "
                "over, the owner can keep it in your standing instructions. It stops working after 30 days without use.", False)

    def close(self) -> None:
        """Release every store connection the request threads opened (one set
        per client). The server calls it on shutdown; on Windows nothing can
        move or delete the store files while a handle is open."""
        with self._mcp_lock:
            mcps, self._mcp = list(self._mcp.values()), {}
        for m in mcps:
            for _, st in getattr(m, "stores", []):
                try:
                    st.close()
                except Exception:
                    pass

    def session_app(self, sid: str | None) -> str | None:
        with self._sess_lock:
            s = self.sessions.get(sid)
            return s[2] if s else None

    def new_session(self, client_id: str, app: str | None = None) -> str:
        sid = secrets.token_urlsafe(24)
        now = time.time()
        with self._sess_lock:
            if len(self.sessions) >= MAX_SESSIONS:
                for k in sorted(self.sessions, key=lambda k: self.sessions[k][1])[
                        :len(self.sessions) - MAX_SESSIONS + 1]:
                    del self.sessions[k]
            self.sessions[sid] = [client_id, now, app]
        return sid

    def touch_session(self, sid: str, client_id: str) -> bool:
        now = time.time()
        with self._sess_lock:
            s = self.sessions.get(sid)
            if not s or s[0] != client_id or now - s[1] > SESSION_IDLE:
                self.sessions.pop(sid, None)
                return False
            s[1] = now
            return True

    def end_session(self, sid: str, client_id: str) -> bool:
        with self._sess_lock:
            s = self.sessions.get(sid)
            if s and s[0] == client_id:
                del self.sessions[sid]
                return True
        return False

    # ---- store import (`fornixdb push`)
    def _import_paths(self, uid: str):
        return self.import_dir / f"{uid}.part", self.import_dir / f"{uid}.json"

    def import_start(self, client_id: str, size: int, sha256: str,
                     cap: int = MAX_IMPORT) -> dict:
        """Begin an upload, or resume the same client's upload of the same
        bytes. The id is derived, so a re-run after a dropped connection picks
        up where it stopped instead of starting over."""
        import hashlib
        if not (0 < size <= cap):
            raise ValueError(f"size must be 1..{cap} bytes")
        if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
            raise ValueError("sha256 must be 64 lowercase hex digits")
        uid = hashlib.sha256(f"{client_id}\x1f{sha256}".encode()).hexdigest()[:32]
        with self._import_lock:
            self._sweep_imports()
            if not self.import_dir.exists():
                self.import_dir.mkdir(mode=0o700)
                from ..db import _restrict_to_owner_path
                _restrict_to_owner_path(self.import_dir, is_dir=True)
            part, meta = self._import_paths(uid)
            self._merged.pop(uid, None)
            if not meta.exists():
                self._drop_uploads(client_id, keep=MAX_UPLOADS - 1)
                part.touch(mode=0o600)
                meta.write_text(json.dumps({"client": client_id, "size": size,
                                            "sha256": sha256, "created": time.time()}))
            return {"id": uid, "received": part.stat().st_size,
                    "chunk_max": MAX_BODY}

    def _drop_uploads(self, client_id: str, keep: int) -> None:
        """Only this login's latest `keep` unfinished uploads stay."""
        mine = []
        for meta in self.import_dir.glob("*.json"):
            try:
                m = json.loads(meta.read_text())
            except (OSError, ValueError):
                continue
            if m.get("client") == client_id:
                mine.append((m.get("created", 0), meta))
        for _, meta in sorted(mine, key=lambda x: x[0], reverse=True)[keep:]:
            meta.with_suffix(".part").unlink(missing_ok=True)
            meta.unlink(missing_ok=True)

    def _import_meta(self, uid: str, client_id: str):
        if len(uid) != 32 or any(c not in "0123456789abcdef" for c in uid):
            return None
        part, meta = self._import_paths(uid)
        try:
            m = json.loads(meta.read_text())
        except (OSError, ValueError):
            return None
        return (part, m) if m.get("client") == client_id else None

    def import_chunk(self, uid: str, client_id: str, offset: int, data: bytes):
        """Append at `offset`. A repeated chunk (a retry whose reply was lost)
        is accepted without writing; a gap is refused with the true offset."""
        with self._import_lock:
            found = self._import_meta(uid, client_id)
            if not found:
                return 404, {"error": "no such upload"}
            part, m = found
            have = part.stat().st_size
            if offset + len(data) <= have:
                return 200, {"received": have}
            if offset != have:
                return 409, {"error": "offset mismatch", "received": have}
            if have + len(data) > m["size"]:
                return 400, {"error": "more bytes than announced", "received": have}
            with open(part, "ab") as f:
                f.write(data)
            return 200, {"received": have + len(data)}

    def import_commit(self, uid: str, client_id: str, label: str, dry_run: bool,
                      sync: bool = False):
        """Verify the upload, then merge it into this server's store."""
        import hashlib
        import sqlite3
        from ..db import connect
        from ..merge import merge_stores
        with self._import_lock:
            done = self._merged.get(uid)
            if done and done[0] == client_id:
                return 200, done[1]          # asked again: the first answer was lost
            found = self._import_meta(uid, client_id)
            if not found:
                return 404, {"error": "no such upload"}
            part, m = found
            if part.stat().st_size != m["size"]:
                return 409, {"error": "upload incomplete",
                             "received": part.stat().st_size}
            h = hashlib.sha256()
            with open(part, "rb") as f:
                for blk in iter(lambda: f.read(1 << 20), b""):
                    h.update(blk)
            if h.hexdigest() != m["sha256"]:
                part.unlink(missing_ok=True)
                self._import_paths(uid)[1].unlink(missing_ok=True)
                return 400, {"error": "checksum mismatch: upload discarded, push again"}
            with open(part, "rb") as f:
                if f.read(16) != b"SQLite format 3\x00":
                    return 400, {"error": "not a SQLite database"}
            target = connect(self.db_path)
            try:
                rep = merge_stores(part, target, label=label, dry_run=dry_run, sync=sync,
                                   target_name="this server", loose=sync,
                                   sent_by=label if sync else None)
            except (sqlite3.DatabaseError, KeyError, IndexError) as e:
                return 400, {"error": f"not a FornixDB store ({type(e).__name__})"}
            except ValueError as e:              # merging a store into itself
                return 400, {"error": str(e)}
            except RuntimeError as e:            # FrozenStoreError: server store read-only
                return 409, {"error": str(e)}
            finally:
                target.close()
            if not dry_run:
                for p in self._import_paths(uid):
                    p.unlink(missing_ok=True)
            from dataclasses import asdict
            counts = asdict(rep)
            counts.pop("source", None)           # a server temp path, not theirs
            out = {"report": [ln.replace(str(part), "upload") for ln in rep.lines()],
                   "counts": counts}
            if not dry_run:
                self._merged[uid] = (client_id, out)
                while len(self._merged) > 50:
                    self._merged.pop(next(iter(self._merged)))
            return 200, out

    def _sweep_imports(self) -> None:
        if not self.import_dir.exists():
            return
        cutoff = time.time() - IMPORT_TTL
        for meta in self.import_dir.glob("*.json"):
            try:
                old = json.loads(meta.read_text()).get("created", 0) < cutoff
            except (OSError, ValueError):
                old = True
            if old:
                meta.with_suffix(".part").unlink(missing_ok=True)
                meta.unlink(missing_ok=True)

    def log(self, rec: dict) -> None:
        """One line per request: who, what, outcome. Never arguments or
        results: those are the owner's private memory."""
        line = json.dumps(rec, ensure_ascii=False)
        with self._log_lock:
            try:
                new = not self.log_path.exists()
                with open(self.log_path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                if new:
                    from ..db import _restrict_to_owner
                    _restrict_to_owner(self.log_path)
            except OSError:
                pass


def _short(v, n: int = 80) -> str | None:
    """A value a client chose, fit for one log field."""
    if not isinstance(v, str):
        return None
    return "".join(ch for ch in v if ch.isprintable())[:n].strip() or None


def _names(d) -> list[str]:
    """The key NAMES of an object, never its values."""
    return sorted(_short(k, 60) or "?" for k in d)[:20] if isinstance(d, dict) else []


def conn_tag(sid: str | None) -> str | None:
    """A short stand-in for an MCP session id, to see in the log which calls
    share a connection without logging the id itself."""
    import hashlib
    return hashlib.sha256(sid.encode()).hexdigest()[:10] if sid else None


_PLAIN_HEADERS = frozenset({
    "host", "accept", "accept-encoding", "accept-language", "authorization", "connection",
    "content-length", "content-type", "user-agent", "mcp-session-id", "mcp-protocol-version",
    "cookie", "origin", "x-forwarded-for", "x-forwarded-proto", "x-forwarded-host",
    "x-real-ip", "cache-control"})


# ------------------------------------------------------------------ pages

_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>FornixDB — {title}</title>
<style>
body{{font:16px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;margin:0;
background:#f6f6f4;color:#1d1d1b}}
main{{max-width:30rem;margin:8vh auto;background:#fff;border:1px solid #ddd;
border-radius:10px;padding:1.6rem 1.8rem}}
h1{{font-size:1.25rem;margin:0 0 .8rem}} label{{display:block;margin:.9rem 0 .25rem;
font-weight:600}} input{{width:100%;box-sizing:border-box;font:inherit;padding:.5rem .6rem;
border:1px solid #bbb;border-radius:6px}} button{{margin-top:1.2rem;font:inherit;
padding:.55rem 1.1rem;border:0;border-radius:6px;background:#1d1d1b;color:#fff}}
.note{{color:#555;font-size:.92rem}} .err{{background:#fdecea;border:1px solid #f5c2bd;
padding:.6rem .8rem;border-radius:6px;margin-bottom:.6rem}} code{{font-size:.9em}}
@media (prefers-color-scheme:dark){{body{{background:#161615;color:#eee}}
main{{background:#222;border-color:#333}} input{{background:#1a1a1a;color:#eee;
border-color:#444}} button{{background:#eee;color:#111}} .note{{color:#aaa}}
.err{{background:#3a1d1a;border-color:#6b2c26}}}}
</style></head><body><main>{body}</main></body></html>"""


def _consent_body(client, q: dict, scope: str, error: str = "") -> str:
    e = html.escape
    u = urlsplit(q.get("redirect_uri", ""))      # the host a browser goes to
    host = (u.hostname or "?") + (f":{u.port}" if u.port else "")
    hidden = "".join(
        f'<input type="hidden" name="{e(k)}" value="{e(v)}">'
        for k, v in q.items()
        if k in ("response_type", "client_id", "redirect_uri", "code_challenge",
                 "code_challenge_method", "state", "scope", "resource"))
    name = client["display_name"] or client["client_name"] or ""
    rights = {"memory.read": "read your memories", "memory.write": "add and change memories",
              "owner-admin": "run owner maintenance (dream) and IMPORT WHOLE STORES "
                                     "into this server"}
    can = ", ".join(rights[s] for s in scope.split() if s in rights)
    err = f'<div class="err">{e(error)}</div>' if error else ""
    return (f"<h1>Allow access to your memory?</h1>{err}"
            f'<p><b>{e(client["client_name"] or "A client")}</b> wants to '
            f"{e(can)}. After you approve, it returns to <code>{e(host)}</code>.</p>"
            f'<form method="post" action="/oauth/authorize">{hidden}'
            f'<label for="n">Name this client</label>'
            f'<input id="n" name="client_display_name" value="{e(name)}" maxlength="60" required>'
            f'<div class="note">Shown on everything it writes, e.g. “Laptop CC”.</div>'
            f'<label for="p">Owner password</label>'
            f'<input id="p" name="password" type="password" autocomplete="current-password" required>'
            f'<label for="t">Authenticator code</label>'
            f'<input id="t" name="totp" inputmode="numeric" autocomplete="one-time-code" '
            f'pattern="[0-9 ]{{6,7}}" required>'
            f"<button>Allow</button></form>")


# ---------------------------------------------------------------- handler

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FornixDB"
    sys_version = ""
    timeout = 30                          # per read: a silent peer is dropped
    head_deadline = 60                    # for a whole request head: so is a trickling one
    body_deadline = 300                   # ... and for a whole body
    hub: Hub = None                       # set by make_server
    _used = None                          # the client's tools this request used

    def setup(self):
        super().setup()
        self.rfile.close()
        self._in = _TimedReader(self.connection, self.timeout)
        self.rfile = io.BufferedReader(self._in)

    def handle_one_request(self):
        self._in.end = time.monotonic() + self.head_deadline
        super().handle_one_request()

    def _tools(self, p: Principal):
        self._used = self.hub.mcp_for(p)
        return self._used

    def log_message(self, fmt, *args):   # the access log replaces stderr noise
        pass

    # ---- plumbing
    def _ip(self) -> str:
        ip = self.client_address[0]
        if self.hub.trust_proxy and ipaddress.ip_address(ip).is_loopback:
            fwd = self.headers.get("X-Forwarded-For", "")
            if fwd:
                ip = fwd.split(",")[-1].strip() or ip
        return ip

    def _cookie(self, name: str) -> str | None:
        from http.cookies import CookieError, SimpleCookie
        c = SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", "") or "")
        except CookieError:
            return None
        m = c.get(name)
        return m.value if m else None

    def _send(self, status: int, body: bytes = b"", ctype: str | None = None,
              headers: dict | None = None) -> None:
        for k, v in (headers or {}).items():
            if any(ch in "\r\n\0" for ch in f"{k}{v}"):
                raise ValueError(f"line break in the {k} header")
        self.send_response(status)
        if ctype:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)
        self._status = status

    def _json(self, status: int, obj, headers: dict | None = None) -> None:
        self._send(status, json.dumps(obj).encode(), "application/json", headers)

    def _page(self, status: int, title: str, body: str) -> None:
        self._send(status, _PAGE.format(title=html.escape(title), body=body).encode(),
                   "text/html; charset=utf-8",
                   # same-origin, NOT no-referrer: under no-referrer a browser
                   # posts the page's own form with `Origin: null`, which the
                   # origin check refuses, so no one could ever sign in. Nothing
                   # leaks across sites either way.
                   {"X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
                    "Content-Security-Policy":
                        "default-src 'none'; style-src 'unsafe-inline'; "
                        "frame-ancestors 'none'; base-uri 'none'"})

    def _body(self) -> bytes | None:
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n < 0 or n > MAX_BODY:
            self._send(413 if n > MAX_BODY else 400)
            return None
        self._in.end = time.monotonic() + self.body_deadline
        try:
            data = self.rfile.read(n) if n else b""
        except TimeoutError:
            self.close_connection = True
            self._send(408)
            return None
        if len(data) != n:                     # peer hung up mid-body
            self.close_connection = True
            self._send(400)
            return None
        self._body_read = True
        return data

    def _form(self) -> dict | None:
        raw = self._body()
        if raw is None:
            return None
        ctype = self.headers.get("Content-Type", "")
        if ctype.startswith("application/json"):
            try:
                d = json.loads(raw or b"{}")
                return {k: str(v) for k, v in d.items()} if isinstance(d, dict) else {}
            except ValueError:
                return {}
        return {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}

    def _limited(self, bucket: str, key: str) -> bool:
        wait = self.hub.limiter.take(bucket, key)
        if wait:
            self._json(429, {"error": "rate_limited"},
                       {"Retry-After": str(max(1, int(wait + 0.999)))})
            return True
        return False

    def _www_auth(self, error: str | None = None, desc: str = "",
                  scope: str | None = None) -> dict:
        v = (f'Bearer resource_metadata="{self.hub.auth.public_url}'
             f'/.well-known/oauth-protected-resource"')
        if error:
            v += f', error="{error}"'
        if desc:
            v += f', error_description="{desc}"'
        if scope:
            v += f', scope="{scope}"'
        return {"WWW-Authenticate": v}

    def _principal(self) -> Principal | None:
        h = self.headers.get("Authorization", "")
        if not h.lower().startswith("bearer "):
            if not self._limited("unauth", self._ip()):
                self._json(401, {"error": "unauthorized"}, self._www_auth())
            return None
        try:
            return self.hub.auth.authenticate(h[7:].strip(), self._ip())
        except AuthError as e:
            if not self._limited("unauth", self._ip()):
                self._json(401, {"error": e.code},
                           self._www_auth(e.code, e.description))
            return None

    def _origin_ok(self) -> bool:
        o = self.headers.get("Origin")
        if not o:
            return True
        try:
            host = urlsplit(o).hostname or ""
        except ValueError:
            return False
        if o in self.hub.allowed_origins:
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return host == "localhost"

    def _route(self, method: str) -> None:
        t0 = time.monotonic()
        self._used = None
        self._status, self._rec, self._body_read = 0, {}, False
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if path == "/":
            # The bare server address is the MCP endpoint too: a connector
            # set up without "/mcp" would otherwise sign in, get 404 on every
            # call, and ask the owner to sign in again forever.
            path = "/mcp"
        try:
            if self.headers.get("Transfer-Encoding"):
                # Not supported, and a body we can't frame must never be read
                # as the next request on this connection.
                self.close_connection = True
                return self._send(411)
            fn = self.ROUTES.get((method, path))
            if fn is None:
                if path == "/mcp":
                    self._send(405, headers={"Allow": "POST, DELETE"})
                else:
                    self._send(404)
            else:
                fn(self)
        except Exception as e:                       # never leak a traceback
            from .. import errlog
            errlog.record(self.hub.db_path, f"http {method} {path}", e)
            if not self._status:
                self._send(500)
        finally:
            if self._used is not None:
                # this thread's connection serves the client's next request too
                self._used._drop_open_write()
            if not self._body_read and self.headers.get("Content-Length", "0") not in ("", "0"):
                # A body we answered without reading (refused early) must not be
                # parsed as the next request on a kept-alive connection.
                self.close_connection = True
            self.hub.log({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "ip": self._ip(),
                          "m": method, "path": path, "status": self._status,
                          "ms": int((time.monotonic() - t0) * 1000), **self._rec})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_DELETE(self):
        self._route("DELETE")

    # ---- discovery
    def h_health(self):
        self._send(200, b"ok", "text/plain")

    def h_prm(self):
        base = self.hub.auth.public_url
        self._json(200, {"resource": base + "/mcp", "authorization_servers": [base],
                         "scopes_supported": list(SCOPES),
                         "bearer_methods_supported": ["header"],
                         "resource_name": "FornixDB memory"})

    def h_asm(self):
        base = self.hub.auth.public_url
        self._json(200, {
            "issuer": base,
            "authorization_endpoint": base + "/oauth/authorize",
            "token_endpoint": base + "/oauth/token",
            "registration_endpoint": base + "/oauth/register",
            "revocation_endpoint": base + "/oauth/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": list(SCOPES),
            "authorization_response_iss_parameter_supported": True})

    # ---- OAuth
    def h_register(self):
        if self._limited("register", self._ip()):
            return
        raw = self._body()
        if raw is None:
            return
        try:
            meta = json.loads(raw or b"{}")
            if not isinstance(meta, dict):
                raise ValueError
        except ValueError:
            return self._json(400, {"error": "invalid_client_metadata"})
        try:
            out = self.hub.auth.register(meta)
        except AuthError as e:
            # e.g. which redirect URI a new client asked for: the owner needs
            # it to allow that client (`server redirects --add`)
            self._rec["refused"] = f"{e.code}: {e.description}"[:300]
            return self._json(400, {"error": e.code, "error_description": e.description})
        self._rec["client"] = out["client_id"]
        self._json(201, out)

    def _authorize_query(self, q: dict):
        """Validate; on a client/redirect problem show a page (never redirect)."""
        try:
            return self.hub.auth.validate_authorize(q)
        except AuthError as e:
            self._page(400, "Cannot authorize",
                       f"<h1>This request can't be authorized</h1>"
                       f"<p>{html.escape(e.description or e.code)}</p>")
            return None

    def _redirect_error(self, q: dict, e: AuthError):
        sep = "&" if "?" in q["redirect_uri"] else "?"
        params = {"error": e.code, "iss": self.hub.auth.public_url}
        if e.description:
            params["error_description"] = e.description
        if q.get("state"):
            params["state"] = q["state"]
        self._send(302, headers={"Location": q["redirect_uri"] + sep + urlencode(params)})

    def h_authorize_get(self):
        q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        client = self._authorize_query(q)
        if client is None:
            return
        try:
            scope = self.hub.auth.check_authorize_params(q)
        except AuthError as e:
            return self._redirect_error(q, e)
        self._page(200, "Allow access", _consent_body(client, q, scope))

    def h_authorize_post(self):
        if self._limited("authorize", self._ip()):
            return
        q = self._form()
        if q is None:
            return
        if not self._origin_ok():
            return self._send(403)
        client = self._authorize_query(q)
        if client is None:
            return
        try:
            scope = self.hub.auth.check_authorize_params(q)
        except AuthError as e:
            return self._redirect_error(q, e)
        auth = self.hub.auth
        try:
            dev = auth.check_owner(q.get("password", ""), q.get("totp", ""),
                                   ip=self._ip(), device=self._cookie(DEVICE_COOKIE))
            code = auth.approve(client["client_id"],
                                q.get("client_display_name", ""), q, scope)
        except AuthError as e:
            self._rec["login"] = "fail"
            if e.reason:
                self._rec["reason"] = e.reason
            return self._page(401, "Allow access",
                              _consent_body(client, q, scope, e.description or e.code))
        self._rec.update(login="ok", client=client["client_id"],
                         device="known" if dev else "new")
        headers = {}
        if not dev:
            # This browser is now a known device: its next login passes any
            # hold a stranger's guessing put on this address (still needs the
            # password and code). Sent only to this path, never to scripts.
            secure = "; Secure" if auth.public_url.startswith("https://") else ""
            headers["Set-Cookie"] = (
                f"{DEVICE_COOKIE}={auth.issue_device(self._ip())}; Path=/oauth/authorize; "
                f"Max-Age={DEVICE_TTL}; HttpOnly; SameSite=Strict{secure}")
        sep = "&" if "?" in q["redirect_uri"] else "?"
        params = {"code": code, "iss": auth.public_url}
        if q.get("state"):
            params["state"] = q["state"]
        headers["Location"] = q["redirect_uri"] + sep + urlencode(params)
        self._send(302, headers=headers)

    def h_token(self):
        if self._limited("token", self._ip()):
            return
        f = self._form()
        if f is None:
            return
        gt = f.get("grant_type")
        try:
            if gt == "authorization_code":
                out = self.hub.auth.exchange_code(f)
            elif gt == "refresh_token":
                out = self.hub.auth.refresh(f)
            else:
                raise AuthError("unsupported_grant_type")
        except AuthError as e:
            self._rec["grant"] = f"{gt}:{e.code}"
            return self._json(401 if e.code == "invalid_client" else 400,
                              {"error": e.code, "error_description": e.description})
        self._rec["grant"] = gt
        self._json(200, out, {"Pragma": "no-cache"})

    def h_revoke(self):
        if self._limited("token", self._ip()):
            return
        f = self._form()
        if f is None:
            return
        self.hub.auth.revoke_token(f.get("token", ""))
        self._send(200)

    # ---- MCP
    def h_mcp_post(self):
        if not self._origin_ok():
            return self._send(403)
        p = self._principal()
        if p is None:
            return
        self._rec["client"] = p.name
        if self._limited("mcp", p.client_id):
            return
        pv = self.headers.get("MCP-Protocol-Version")
        if pv and pv not in SUPPORTED_VERSIONS:
            return self._mcp_modern(p, pv)      # 2026-07-28, or one not spoken
        raw = self._body()
        if raw is None:
            return
        try:
            msg = json.loads(raw)
        except (ValueError, RecursionError):
            msg = None
        from .mcp_server import modern_version
        if isinstance(msg, dict) and modern_version(msg) is not None:
            return self._mcp_modern(p, pv, msg)     # made the new way, header left out
        # only a request made the old way has a session: a stale id on one
        # made the new way must not turn its answer into a bare 404
        sid = self.headers.get("Mcp-Session-Id")
        if sid and not self.hub.touch_session(sid, p.client_id):
            return self._send(404)
        if msg is None:
            self._rec["refused"] = "parse error"
            return self._json(400, {"jsonrpc": "2.0", "id": None,
                                    "error": {"code": -32700, "message": "parse error"}})
        if not isinstance(msg, dict):
            # A list would be many calls behind one rate-limit token and one
            # log line. No current client sends one.
            why = "send one message per request" if isinstance(msg, list) else "invalid request"
            self._rec["refused"] = why
            return self._json(400, {"jsonrpc": "2.0", "id": None,
                                    "error": {"code": -32600, "message": why}})
        headers: dict = {}
        r = self._rpc(p, msg, headers)
        if r is None:
            return self._send(202, headers=headers)
        self._json(200, r, headers)

    def _mcp_modern(self, p: Principal, pv: str | None, msg: dict | None = None):
        """A request made the way of revision 2026-07-28: no handshake and no
        session; the request says its version in a header and again in its
        body, and both must agree. Served beside the handshake, so a client
        of either kind works. A refusal carries its reason in the body (the
        client reads it to tell this server from one that only shakes hands)
        and in the request log."""
        from .mcp_server import (MODERN_VERSION, modern_discover, modern_error,
                                 modern_refusal, modern_result, modern_version,
                                 unsupported_version)
        if msg is None:
            raw = self._body()
            if raw is None:
                return
            try:
                msg = json.loads(raw)
            except (ValueError, RecursionError):
                msg = None
            if not isinstance(msg, dict):
                self._rec["refused"] = "parse error" if msg is None else "invalid request"
                return self._json(400, {"jsonrpc": "2.0", "id": None, "error": {
                    "code": -32700 if msg is None else -32600,
                    "message": self._rec["refused"]}})
        mid, method = msg.get("id"), msg.get("method", "")
        self._rec["rpc"] = _short(method) if isinstance(method, str) else None

        def no(status, resp):
            self._rec["refused"] = str(resp["error"]["message"])[:80]
            return self._json(status, resp)
        said = modern_version(msg)
        if pv is not None and pv != MODERN_VERSION and said in (None, pv):
            self._rec["refused"] = f"MCP-Protocol-Version {pv}"[:80]
            return self._json(400, unsupported_version(mid, pv))
        if mid is None:
            return self._send(202)              # a notification: nothing to do
        if said is None:
            return no(400, modern_error(
                mid, -32602, "missing _meta field io.modelcontextprotocol/protocolVersion"))
        wrong = self._header_mismatch(pv, msg, said)
        if wrong:
            return no(400, modern_error(mid, -32020, "Header mismatch: " + wrong))
        refused = modern_refusal(msg)
        if refused:
            return no(404 if refused["error"]["code"] == -32601 else 400, refused)
        if method == "server/discover":
            return self._json(200, modern_discover(mid))
        self._json(200, modern_result(method, self._rpc(p, msg, {}, modern=True)))

    def _header_mismatch(self, pv: str | None, msg: dict, said) -> str:
        """What the headers of a 2026-07-28 request say differently from its
        body, or ''. The headers let a proxy route without reading the body,
        so the two must not be able to disagree."""
        import base64
        if pv is None:
            return "the MCP-Protocol-Version header is missing"
        if pv != said:
            return "the MCP-Protocol-Version header does not match the body"
        method = msg.get("method")
        if self.headers.get("Mcp-Method") != method:
            return "the Mcp-Method header is missing or does not match the body"
        if method == "tools/call":
            name = self.headers.get("Mcp-Name")
            if name and name.startswith("=?base64?") and name.endswith("?="):
                try:
                    name = base64.b64decode(name[9:-2], validate=True).decode("utf-8")
                except ValueError:
                    name = None
            if not name or name != (msg.get("params") or {}).get("name"):
                return "the Mcp-Name header is missing or does not match the body"
        return ""

    def _rpc(self, p: Principal, m: dict, headers: dict, modern: bool = False) -> dict | None:
        from ..auth import PASS_PREFIX
        from ..origin import CALL
        method, mid = m.get("method", ""), m.get("id")
        params = m.get("params") if isinstance(m.get("params"), dict) else {}
        self._rec["rpc"] = _short(method)
        mcp = self._tools(p)
        # made the 2026-07-28 way there is no session: a session id sent anyway
        # is ignored, and the app is named by each request itself
        sid = None if modern else self.headers.get("Mcp-Session-Id")
        app = self.hub.session_app(sid)
        if modern:
            ci = (params.get("_meta") or {}).get("io.modelcontextprotocol/clientInfo")
            ci = ci if isinstance(ci, dict) else {}
            app = " ".join(filter(None, (_short(ci.get("name")), _short(ci.get("version"), 30)))
                           ) or None
        # Which app is calling, as far as it says: names only, no contents.
        self._rec.update({k: v for k, v in (
            ("app", app), ("conn", conn_tag(sid)), ("ua", _short(self.headers.get("User-Agent"))),
            ("meta", _names(params.get("_meta"))),
            ("hdr", sorted({h.lower() for h in self.headers} - _PLAIN_HEADERS)[:20])) if v})
        if method == "initialize":
            ci = params.get("clientInfo")
            ci = ci if isinstance(ci, dict) else {}
            app = " ".join(filter(None, (_short(ci.get("name")), _short(ci.get("version"), 30)))
                           ) or None
            self._rec.update(app=app, info=_names(ci), caps=_names(params.get("capabilities")))
        if method == "initialize":
            r = mcp.handle(m)
            want = params.get("protocolVersion")
            r["result"]["protocolVersion"] = (want if want in SUPPORTED_VERSIONS
                                              else LATEST_VERSION)
            headers["Mcp-Session-Id"] = new = self.hub.new_session(p.client_id, app)
            self._rec["conn"] = conn_tag(new)
            return r
        if method == "tools/list":
            from .mcp_server import active_tools
            tools = [t for t in active_tools(mcp.store)
                     if (required_scope(t["name"]) or "-") in p.scope]
            if p.kind == "oauth" and "memory.write" in p.scope:
                tools = [{**t, "inputSchema": {**t["inputSchema"], "properties": {
                              **t["inputSchema"]["properties"], "pass": PASS_PARAM}}}
                         if t["name"] in PASSED_TOOLS else t for t in tools]
                tools.append(INTRODUCE_TOOL)
            return {"jsonrpc": "2.0", "id": mid, "result": {"tools": tools}}
        if method == "tools/call":
            name = params.get("name", "")
            if not isinstance(name, str):
                return {"jsonrpc": "2.0", "id": mid, "error":
                        {"code": -32602, "message": "the tool's name must be a text"}}
            self._rec["tool"] = _short(name)
            need = required_scope(name)
            if need is None:
                return {"jsonrpc": "2.0", "id": mid, "error":
                        {"code": -32602, "message": f"unknown tool: {name}"}}
            if need not in p.scope:
                return {"jsonrpc": "2.0", "id": mid, "result": {
                    "content": [{"type": "text", "text":
                                 f"refused: {name} needs the {need} scope, which "
                                 f"this client was not granted"}],
                    "isError": True}}
            args = params.get("arguments")
            args = dict(args) if isinstance(args, dict) else {}
            from ._mcp_args import too_deep
            if too_deep(args):
                return {"jsonrpc": "2.0", "id": mid, "error":
                        {"code": -32602, "message": "arguments are nested too deep"}}

            def say(text, err=True):
                return {"jsonrpc": "2.0", "id": mid, "result": {
                    "content": [{"type": "text", "text": text}], "isError": err}}
            if name == "introduce" and p.kind == "oauth":
                return say(*self.hub.introduce(p, args))
            # a tool that is off unless the owner turns it on stays off for a
            # client that knows its name: hiding it from the list is not enough
            from .mcp_server import DEFAULT_OFF_TOOLS, tools_disabled
            if name in DEFAULT_OFF_TOOLS and name in tools_disabled(mcp.store):
                return say(f"refused: {name} is off on this server. The owner turns it on "
                           f"with `fornixdb tools enable {name}` on the server.")
            # A pass belongs in its own field. Anywhere else it would be stored,
            # or logged with a query, where others can read it.
            if PASS_PREFIX in json.dumps({k: v for k, v in args.items()
                                          if not (k == "pass" and name in PASSED_TOOLS)}):
                return say("refused: the text contains a sender's pass. Nothing was saved. "
                           "Send it only as `pass`, and leave it out of the text.")
            looks = name == "review_candidates" and not (args.get("discard") or args.get("clear"))
            peek = False
            if name == "startup_context":      # it answers anyone, but uses reminders up
                peek = bool(self._unintroduced(p, "", args.pop("pass", None)))
            elif looks:
                args.pop("pass", None)
            elif name in CHANGES:
                why = self._unintroduced(p, CHANGES[name], args.pop("pass", None))
                if why:
                    return say("refused: " + why)
            elif name == "remind_me":          # a due one is told to the owner's sessions
                why = self._unintroduced(p, "setting a reminder", args.get("pass"))
                if why:                        # (the pass stays: evidence() reads it)
                    return say("refused: " + why)
            from ..origin import SAVE_TOOLS
            ev = self.hub.evidence(p, name, args) if name in SAVE_TOOLS else {}
            if ev.get("hold"):
                self._rec["hold"] = ev["hold"]
            tok = CALL.set({**ev, "app": app, "conn": conn_tag(sid),
                            "may_write": "memory.write" in p.scope and not peek})
            try:
                return mcp.handle({**m, "params": {**params, "arguments": args}})
            finally:
                CALL.reset(tok)
        return mcp.handle(m)

    def h_mcp_delete(self):
        p = self._principal()
        if p is None:
            return
        sid = self.headers.get("Mcp-Session-Id", "")
        self._send(204 if self.hub.end_session(sid, p.client_id) else 404)

    # ---- Claude Code hooks of machines whose memory lives here
    def _hook_call(self, fn):
        if not self._origin_ok():
            return self._send(403)
        p = self._principal()
        if p is None:
            return
        self._rec["client"] = p.name
        if "memory.write" not in p.scope:
            return self._json(403, {"error": "insufficient_scope"},
                              self._www_auth("insufficient_scope",
                                             "hooks need memory.write", "memory.write"))
        if self._limited("mcp", p.client_id):
            return
        d = self._json_body()
        if d is None:
            return
        store = self._tools(p).store
        from ..proactive import WRITE_CMD
        cmd = d.get("write_cmd")
        tok = WRITE_CMD.set(cmd[:300] if isinstance(cmd, str) and cmd.strip() else None)
        try:
            out = fn(store, p, d)
        except (KeyError, TypeError, ValueError) as e:
            return self._json(400, {"error": f"bad hook payload ({type(e).__name__})"})
        except RuntimeError as e:            # FrozenStoreError and kin
            return self._json(409, {"error": str(e)})
        finally:
            WRITE_CMD.reset(tok)
        self._json(200, out)

    # ---- a remote machine's `fornixdb <verb>`, run here against this store
    def h_cli(self):
        from .. import cli
        if not self._origin_ok():
            return self._send(403)
        p = self._principal()
        if p is None:
            return
        self._rec["client"] = p.name
        if self._limited("mcp", p.client_id):
            return
        d = self._json_body()
        if d is None:
            return
        argv = d.get("argv")
        if (not isinstance(argv, list) or not argv or len(argv) > 200
                or not all(isinstance(a, str) and len(a) <= 100_000 for a in argv)):
            return self._json(400, {"error": "argv must be a list of strings"})
        lead = []
        while argv and argv[0].startswith("-"):   # only --json may precede the verb
            if argv[0] != "--json":
                return self._json(400, {"error": f"option not allowed remotely: {argv[0]}"})
            lead.append(argv.pop(0))
        if not argv:
            return self._json(400, {"error": "no command"})
        verb = argv[0]
        self._rec["cli"] = verb
        if verb not in cli.REMOTE_READ_VERBS and verb not in cli.REMOTE_WRITE_VERBS:
            return self._json(400, {"error": f"`{verb}` is not available remotely: it "
                                             "touches the server's own files or settings"})

        def guard(args):
            """Decides on what was understood, not on how it was spelled."""
            need = cli.remote_scope(args)
            if need not in p.scope:
                raise cli.RemoteRefused(f"`{verb}` needs the {need} scope")
            for flag in ("shared", "hosted"):
                if getattr(args, flag, False):
                    raise cli.RemoteRefused(f"--{flag} is not available remotely")
            if hasattr(args, "local"):
                args.local = True         # a miss here never goes on to another server
            what = CLI_REPLACES.get(verb)
            if verb == "task" and need == "memory.write":
                what = CHANGES["update_task"]
            elif verb == "store" and (args.supersedes or self._title_in_use(p, args.name)):
                what = "replacing a memory"
            elif verb == "link" and args.relation == "supersedes":
                what = "marking a memory as replaced"
            elif verb == "candidates" and (args.discard or args.clear):
                what = CHANGES["review_candidates"]
            elif verb == "projects" and args.apply:
                what = "rewriting project labels"
            elif verb == "due" and not (args.peek or args.audit):
                what = "taking a due reminder (`due --peek` only looks)"
            elif verb == "remind":
                what = "setting a reminder"
            elif verb == "irrelevant" and args.retract is not None:
                what = "taking back an 'irrelevant' mark"
            why = self._unintroduced(p, what, tool=verb not in CLI_NO_TOOL and "other"
                                     ) if what else None
            if why:
                raise cli.RemoteRefused(why)

        full = ["--db", str(self.hub.db_path)]
        if not self.hub.shared:
            full.append("--no-shared")
        out, err, refused = _CappedIO(), _CappedIO(), None
        import contextlib
        with self.hub._cli_lock:              # stdout redirection is process-wide
            wtok = cli.REMOTE_WRITER.set(p.name)
            cwd = d.get("cwd")
            ctok = cli.REMOTE_CWD.set(cwd[:4096] if isinstance(cwd, str) and cwd else "/")
            gtok = cli.REMOTE_GUARD.set(guard)
            stok = cli.REMOTE_SESSION.set(_short(d.get("session_id"), 100) or "")
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    try:
                        # _main: the large-answer guard is the asking
                        # computer's (its caller, its log), never the server's
                        rc = cli._main(full + lead + argv)
                    except cli.RemoteRefused as e:
                        refused = str(e)
                    except SystemExit as e:   # argparse: --help, bad arguments
                        rc = e.code if isinstance(e.code, int) else (0 if e.code is None else 2)
                    except Exception as e:     # already journaled by cli._main
                        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
                        rc = 1
            finally:
                cli.REMOTE_WRITER.reset(wtok)
                cli.REMOTE_CWD.reset(ctok)
                cli.REMOTE_SESSION.reset(stok)
                cli.REMOTE_GUARD.reset(gtok)
        if refused:
            return self._json(403, {"error": refused})
        if out.cut:     # a cut answer is not the answer: say so, never rc 0
            rc = 3
            print(f"fornixdb: the answer was {out.total:,} characters, past this server's "
                  f"limit of {out.cap:,}, so it was cut and is not usable. Narrow the "
                  "request (a later --since, a smaller --limit, --current for timeline) "
                  "and ask again.", file=err)
        self._rec["rc"] = rc
        self._json(200, {"rc": rc or 0, "stdout": "" if out.cut else out.getvalue(),
                         "stderr": err.getvalue()})

    @staticmethod
    def _opt(d: dict, k: str) -> str | None:
        v = d.get(k)
        if v is not None and not isinstance(v, str):
            raise TypeError(k)
        return v or None

    def h_hook_recall(self):
        from .claude_code_recall import recall_block
        self._rec["hook"] = "recall"

        def run(store, p, d):
            prompt = d["prompt"]
            if not isinstance(prompt, str):
                raise TypeError("prompt")
            return {"block": recall_block(store, prompt[:20000],
                                          self._opt(d, "session_id"),
                                          self._opt(d, "project"), here=True,
                                          said=self._opt(d, "said"),
                                          reminders=not self._unintroduced(p, ""))}
        self._hook_call(run)

    def h_hook_pulse(self):
        from .claude_code_cadence import THOUGHT_CHARS, pulse_block
        self._rec["hook"] = "pulse"

        def run(store, p, d):
            thought = d["thought"]
            if not isinstance(thought, str):
                raise TypeError("thought")
            return {"block": pulse_block(store, thought[:THOUGHT_CHARS * 4],
                                         self._opt(d, "session_id"),
                                         self._opt(d, "project")) or ""}
        self._hook_call(run)

    def h_hook_ping(self):
        self._rec["hook"] = "ping"
        self._hook_call(lambda store, p, d: {"client": p.name,
                                             "scope": sorted(p.scope)})

    # ---- shared tasks: the one copy lives here (see tasks.py)
    def _title_in_use(self, p: Principal, name) -> bool:
        old = self._tools(p).store.by_name(name)
        return old is not None and old["superseded_by"] is None

    def _unintroduced(self, p: Principal, what: str, given=None,
                      tool: bool | str = True) -> str | None:
        """Why this login may not do `what`, or None. Tasks and the registry are
        shown to sessions on the owner's computers, and a memory forgotten or
        replaced here goes from every computer that syncs, so they follow the
        inbox's rule. `tool` is True for a memory tool itself, "other" for a
        command that a tool can do too, False for one that none can."""
        if p.kind != "oauth" or not self.hub.auth.introduced_only():
            return None
        if isinstance(given, str) and self.hub.auth.check_pass(given, p.client_id):
            return None
        if not tool:
            return (f"on this server {what} is only for the owner's computers and tokens, and "
                    "no memory tool does it: ask the owner, or a session on the owner's "
                    "computer, which uses that computer's own `fornixdb`.")
        return (f"on this server {what} is only for senders its owner introduced. "
                + ("Send your `pass`" if tool is True else
                   "A command can't carry a pass: use the memory tool and send yours there")
                + "; a session on the owner's computer uses that computer's own `fornixdb`.")

    def h_tasks(self):
        from .. import tasks
        p = self._scoped("memory.read")
        if p is None:
            return
        if self._limited("mcp", p.client_id):
            return
        d = self._json_body()
        if d is None:
            return
        self._rec["client"] = p.name
        self._rec["hook"] = "tasks"
        store = self._tools(p).store
        try:
            if d.get("list"):
                return self._json(200, tasks.snapshot(
                    store.conn, since=int(d.get("since") or 0),
                    finished=bool(d.get("finished")), task=self._opt(d, "task")))
            if "memory.write" not in p.scope:
                return self._json(403, {"error": "changing a task needs memory.write"})
            why = self._unintroduced(p, CHANGES["update_task"])
            if why:
                return self._json(403, {"error": why})
            c, op = d["change"], d["op_id"]
            if not isinstance(c, dict) or not (isinstance(op, str) and 8 <= len(op) <= 64):
                raise TypeError("change")
            age = float(d.get("age") or 0)
            out = tasks.change(store, c, by=p.name, session=_short(d.get("session"), 100),
                               here=True, op_id=op, age=age)
            self._json(200, {"task": out["task"], "said": out["said"]})
        except tasks.TaskError as e:
            self._json(409, {"error": str(e)})
        except (KeyError, TypeError, ValueError) as e:
            self._json(400, {"error": f"bad task request ({type(e).__name__})"})
        except RuntimeError as e:            # FrozenStoreError and kin
            self._json(409, {"error": str(e)})

    # ---- the capability registry: the one copy lives here (see registry_sync.py)
    def h_registry(self):
        from .. import registry_sync as rs
        p = self._scoped("memory.read")
        if p is None:
            return
        if self._limited("mcp", p.client_id):
            return
        d = self._json_body()
        if d is None:
            return
        self._rec["client"] = p.name
        self._rec["hook"] = "registry"
        conn = self._tools(p).store.conn
        try:
            if d.get("list"):
                return self._json(200, rs.snapshot(conn))
            if "memory.write" not in p.scope:
                return self._json(403, {"error": "changing the registry needs memory.write"})
            why = self._unintroduced(p, CHANGES["update_provider"])
            if why:
                return self._json(403, {"error": why})
            c, op = d["change"], d["op_id"]
            if not isinstance(c, dict) or not (isinstance(op, str) and 8 <= len(op) <= 64):
                raise TypeError("change")
            given = _short(d.get("by"), 60)
            by = f"{given} [{p.name}]" if given else p.name
            out = rs.server_change(conn, c, by=by, op_id=op, age=float(d.get("age") or 0),
                                   computer=rs.computer_of(p.name, p.kind, p.assistant),
                                   login=p.client_id)
            self._json(200, out)
        except rs.Refused as e:
            self._json(e.status, {"error": str(e)})
        except (KeyError, TypeError, ValueError) as e:
            self._json(400, {"error": f"bad registry request ({type(e).__name__})"})
        except RuntimeError as e:            # FrozenStoreError and kin
            self._json(409, {"error": str(e)})

    def h_report(self):
        """A computer reports a save one of its sessions is about to make through
        a connector. Only a computer's own token can: a connector login saying
        "a computer did this" proves nothing."""
        p = self._scoped("memory.write")
        if p is None:
            return
        if self._limited("mcp", p.client_id):
            return
        d = self._json_body()
        if d is None:
            return
        self._rec["hook"] = "report"
        if p.kind != "static":
            return self._json(403, {"error": "reports need a computer's token"})
        fp, session = d.get("fingerprint"), d.get("session_id")
        if not (isinstance(fp, str) and len(fp) == 64
                and all(c in "0123456789abcdef" for c in fp)):
            return self._json(400, {"error": "fingerprint must be 64 lowercase hex digits"})
        self.hub.auth.add_claim(p.client_id, fp, _short(session, 100))
        self._json(200, {"ok": True})

    def h_hook_session(self):
        from .claude_code_session_end import record_capture
        self._rec["hook"] = "session"

        def run(store, p, d):
            cap = {k: d[k] for k in ("session_id", "project", "gist", "detail",
                                     "started", "ended", "source_ref")}
            for k, v in cap.items():
                if v is not None and not isinstance(v, str):
                    raise TypeError(k)
            if not cap["session_id"] or not cap["gist"]:
                raise ValueError("session_id and gist are required")
            cap["user_turns"] = int(d.get("user_turns") or 0)
            return {"status": record_capture(store, cap, writer=p.name)}
        self._hook_call(run)

    # ---- store import (owner-admin only)
    def _admin(self) -> Principal | None:
        if not self._origin_ok():
            self._send(403)
            return None
        p = self._principal()
        if p is None:
            return None
        self._rec["client"] = p.name
        if "owner-admin" not in p.scope:
            self._json(403, {"error": "insufficient_scope"},
                       self._www_auth("insufficient_scope",
                                      "store import needs owner-admin", "owner-admin"))
            return None
        if self._limited("upload", p.client_id):
            return None
        return p

    def _json_body(self) -> dict | None:
        raw = self._body()
        if raw is None:
            return None
        try:
            d = json.loads(raw or b"{}")
        except ValueError:
            d = None
        if not isinstance(d, dict):
            self._json(400, {"error": "expected a JSON object"})
            return None
        return d

    def _scoped(self, *need: str) -> Principal | None:
        """The caller, if its token carries every scope in `need`."""
        if not self._origin_ok():
            self._send(403)
            return None
        p = self._principal()
        if p is None:
            return None
        self._rec["client"] = p.name
        if not set(need) <= p.scope:
            self._json(403, {"error": "insufficient_scope"},
                       self._www_auth("insufficient_scope", "sync needs " + " ".join(need),
                                      " ".join(need)))
            return None
        if p.assistant:
            self._json(403, {"error": "this is an assistant's token: a computer needs its "
                                      "own (`server token create --name NAME`)"})
            return None
        return p

    # ---- local-first sync (sync.py): machines keep their own stores
    def h_sync_info(self):
        p = self._scoped("memory.read")
        if p is None:
            return
        d = self._json_body()
        if d is None:
            return
        since = d.get("since")
        since = since if type(since) is int and 0 <= since < 2 ** 63 else 0
        from ..sync import auto_topic
        self._json(200, {**self.hub.sync_info(since), "inbox": auto_topic(p.name)})

    def h_sync_corrections(self):
        self.h_sync_pull(corrections=True)

    def h_sync_pull(self, corrections: bool = False):
        p = self._scoped("memory.read")
        if p is None:
            return
        if self._limited("mcp", p.client_id):
            return
        d = self._json_body()
        if d is None:
            return
        try:
            since, limit = int(d.get("since", 0)), int(d.get("limit", 0))
        except (TypeError, ValueError):
            return self._json(400, {"error": "since and limit must be integers"})
        client, held, inbox = None, [], None
        if corrections:
            client, held = d.get("store"), d.get("held", [])
            if not (isinstance(client, str) and client and isinstance(held, list)
                    and all(type(h) is int for h in held)):
                return self._json(400, {"error": "store must be a string and held a "
                                                 "list of integers"})
            from ..sync import clean_inbox
            try:
                # a topic of an unusual shape was allowed once: it still gets its
                # notes, and AuthStore.inboxes() shows it to nobody
                inbox = clean_inbox(d.get("inbox"))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            if inbox and p.kind != "static":
                return self._json(403, {"error": "an inbox needs a computer's own token "
                                                 "(`server token create --name NAME`)"})
        store = d.get("store")
        if isinstance(store, str) and 0 < len(store) <= 100 and p.kind == "static":
            self.hub.auth.note_inbox(p.client_id, store, inbox)   # two-way has none
        data, out = self.hub.sync_page(since, limit, client=client, held=held,
                                       inbox=inbox, client_id=p.client_id,
                                       asker=store if isinstance(store, str) else None)
        self._rec.update(sync="corrections" if corrections else "pull",
                         rows=out["memories"])
        self._send(200, data, "application/octet-stream",
                   {"X-Sync-Next": str(out["next"]), "X-Sync-More": "1" if out["more"] else "0",
                    "X-Sync-Mark": out["mark"] or ""})

    def _computer(self) -> Principal | None:
        """The caller, if it is a computer that may send its memories here: its
        own token, not a browser sign-in."""
        p = self._scoped("memory.read", "memory.write")
        if p is None:
            return None
        if p.kind != "static":
            self._json(403, {"error": "sending a store needs a computer's own token "
                                      "(`server token create --name NAME`)"})
            return None
        return None if self._limited("upload", p.client_id) else p

    def h_sync_push_start(self):
        p = self._computer()
        if p is None:
            return
        d = self._json_body()
        if d is None:
            return
        try:
            out = self.hub.import_start(p.client_id, int(d.get("size", 0)),
                                        str(d.get("sha256", "")), MAX_SYNC)
        except (TypeError, ValueError) as e:
            return self._json(400, {"error": str(e)})
        self._rec["sync"] = "push-start"
        self._json(200, out)

    def h_sync_push_chunk(self):
        p = self._computer()
        if p is None:
            return
        q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        try:
            offset = int(q.get("offset", ""))
        except ValueError:
            return self._json(400, {"error": "offset required"})
        data = self._body()
        if data is None:
            return
        status, out = self.hub.import_chunk(q.get("id", ""), p.client_id, offset, data)
        self._rec["sync"] = "push-chunk"
        self._json(status, out)

    def h_sync_push_commit(self):
        p = self._computer()
        if p is None:
            return
        d = self._json_body()
        if d is None:
            return
        # rows that carry no writer are stamped with the token's client name
        status, out = self.hub.import_commit(str(d.get("id", "")), p.client_id,
                                             p.name, False, sync=True)
        if status == 200:
            out = {**out, "journal": self.hub.journal_state()}
        self._rec["sync"] = "push"
        self._json(status, out)

    def h_import_start(self):
        p = self._admin()
        if p is None:
            return
        d = self._json_body()
        if d is None:
            return
        try:
            out = self.hub.import_start(p.client_id, int(d.get("size", 0)),
                                        str(d.get("sha256", "")))
        except (TypeError, ValueError) as e:
            return self._json(400, {"error": str(e)})
        self._rec["import"] = "start"
        self._json(200, out)

    def h_import_chunk(self):
        p = self._admin()
        if p is None:
            return
        q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        try:
            offset = int(q.get("offset", ""))
        except ValueError:
            return self._json(400, {"error": "offset required"})
        data = self._body()
        if data is None:
            return
        status, out = self.hub.import_chunk(q.get("id", ""), p.client_id, offset, data)
        self._rec["import"] = "chunk"
        self._json(status, out)

    def h_import_commit(self):
        p = self._admin()
        if p is None:
            return
        d = self._json_body()
        if d is None:
            return
        label = str(d.get("label") or p.name)[:100]
        status, out = self.hub.import_commit(str(d.get("id", "")), p.client_id,
                                             label, bool(d.get("dry_run")))
        self._rec["import"] = "dry-run" if d.get("dry_run") else "commit"
        self._json(status, out)

    ROUTES = {
        ("GET", "/healthz"): h_health,
        ("GET", "/.well-known/oauth-protected-resource"): h_prm,
        ("GET", "/.well-known/oauth-protected-resource/mcp"): h_prm,
        ("GET", "/.well-known/oauth-authorization-server"): h_asm,
        ("POST", "/oauth/register"): h_register,
        ("GET", "/oauth/authorize"): h_authorize_get,
        ("POST", "/oauth/authorize"): h_authorize_post,
        ("POST", "/oauth/token"): h_token,
        ("POST", "/oauth/revoke"): h_revoke,
        ("POST", "/mcp"): h_mcp_post,
        ("DELETE", "/mcp"): h_mcp_delete,
        ("POST", "/admin/import/start"): h_import_start,
        ("POST", "/admin/import/chunk"): h_import_chunk,
        ("POST", "/admin/import/commit"): h_import_commit,
        ("POST", "/sync/info"): h_sync_info,
        ("POST", "/sync/pull"): h_sync_pull,
        ("POST", "/sync/corrections"): h_sync_corrections,
        ("POST", "/sync/push/start"): h_sync_push_start,
        ("POST", "/sync/push/chunk"): h_sync_push_chunk,
        ("POST", "/sync/push/commit"): h_sync_push_commit,
        ("POST", "/hook/recall"): h_hook_recall,
        ("POST", "/hook/pulse"): h_hook_pulse,
        ("POST", "/hook/session"): h_hook_session,
        ("POST", "/hook/ping"): h_hook_ping,
        ("POST", "/report"): h_report,
        ("POST", "/tasks"): h_tasks,
        ("POST", "/registry"): h_registry,
        ("POST", "/cli"): h_cli,
    }


# ------------------------------------------------------------------ serve

def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


HANDSHAKE_TIMEOUT = 10        # seconds a new TLS connection gets to finish its handshake
MAX_CONNECTIONS = 64          # open connections served at once; the rest are closed at accept


class _Server(ThreadingHTTPServer):
    """ThreadingHTTPServer with two guards. TLS is negotiated per connection in
    its worker thread (wrapping the listening socket would run every handshake
    on the one accept thread, so a client that connects and never speaks would
    stall everyone). And the number of connections served at once is capped,
    so idle sockets cannot use up threads without bound."""
    daemon_threads = True
    ssl_ctx: ssl.SSLContext | None = None

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def finish_request(self, request, client_address):
        if self.ssl_ctx is None:
            return super().finish_request(request, client_address)
        try:
            request.settimeout(HANDSHAKE_TIMEOUT)
            tls = self.ssl_ctx.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            return                      # the raw socket is closed by shutdown_request
        try:
            super().finish_request(tls, client_address)
        finally:
            try:
                tls.close()
            except OSError:
                pass


def make_server(hub: Hub, host: str = "127.0.0.1", port: int = 8765, *,
                tls_cert: str | None = None, tls_key: str | None = None,
                insecure_lan: bool = False) -> "_Server":
    """Build (not start) the server, enforcing the bind policy."""
    if not hub.auth.initialized():
        raise SystemExit("server not set up: run `fornixdb server init` first")
    tls = bool(tls_cert)
    if tls_cert and not tls_key:
        raise SystemExit("--tls-cert needs --tls-key")
    if not _is_loopback(host) and not tls and not insecure_lan:
        raise SystemExit(
            f"refusing to serve plain http on {host}: anyone on that network could "
            "read your memories and tokens in transit. Use --tls-cert/--tls-key, "
            "bind 127.0.0.1 behind a TLS reverse proxy, or pass --insecure-lan "
            "if you accept that risk on a network you trust.")
    handler = type("BoundHandler", (Handler,), {"hub": hub})
    if tls:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(tls_cert, tls_key)      # fail at start, not at first client
    srv = _Server((host, port), handler)
    if tls:
        srv.ssl_ctx = ctx
    return srv


def _shared_count() -> int:
    """How many live memories this computer's shared file holds; it is only
    looked at, never created."""
    import sqlite3
    from ..db import refuse_emptied, shared_db_path
    try:
        path = shared_db_path()
        if not path.exists():
            return 0
        refuse_emptied(path)
        c = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            return c.execute("SELECT count(*) FROM memory WHERE superseded_time IS NULL"
                             ).fetchone()[0]
        finally:
            c.close()
    except (OSError, ValueError, sqlite3.Error):
        return 0


def serve(db_path, auth_path, host="127.0.0.1", port=8765, *, tls_cert=None,
          tls_key=None, insecure_lan=False, trust_proxy=False, shared=False) -> int:
    auth = AuthStore(auth_path)
    hub = Hub(db_path, auth, shared=shared, trust_proxy=trust_proxy)
    srv = make_server(hub, host, port, tls_cert=tls_cert, tls_key=tls_key,
                      insecure_lan=insecure_lan)
    scheme = "https" if tls_cert else "http"
    print(f"FornixDB serving MCP at {scheme}://{host}:{srv.server_address[1]}/mcp "
          f"(public URL {auth.public_url}/mcp)", file=sys.stderr)
    if insecure_lan and not tls_cert and not _is_loopback(host):
        print("WARNING: plain http on a network interface (--insecure-lan). "
              "Memories and tokens cross the network unencrypted.", file=sys.stderr)
    left_out = 0 if shared else _shared_count()
    if left_out:
        print(f"NOTE: this computer's shared memories ({left_out}) are not served: clients "
              "see only this server's own store. Start with --with-shared to include them.",
              file=sys.stderr)
    if auth.locked():
        print("NOTE: the server is LOCKED — every token is refused until "
              "`fornixdb server unlock`.", file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        hub.close()
        auth.close()                # the file is free as soon as the server stops
    return 0
