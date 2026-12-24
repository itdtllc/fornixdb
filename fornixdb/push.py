"""Push this machine's store into a hosted FornixDB server — the one-time move
that makes the server this machine's memory.

    FORNIXDB_URL=https://memory.example.com FORNIXDB_TOKEN=fdb_… \\
        fornixdb push [--dry-run] [--label NAME] [--freeze]

What happens:
  1. a consistent snapshot of the local store is taken (SQLite online backup,
     so a session writing meanwhile is not disturbed and nothing is half-read);
  2. the snapshot is uploaded in chunks of at most 1 MiB. Every chunk is
     retried on a dropped connection, and a later run of the same snapshot
     resumes where the last one stopped;
  3. the server checks the checksum, then merges it exactly as `fornixdb merge`
     does: history, supersede chains, links, topics, reminders kept; safe to
     run again, rows already pushed are skipped.

The token needs the owner-admin scope (`fornixdb server token create --scope
"memory.read memory.write owner-admin"`). It is read from FORNIXDB_TOKEN or
--token-file, never from the command line, so it stays out of shell history.

`--freeze` makes the local store read-only after a successful push, so
nothing keeps writing to a copy that is no longer the memory. Only use it once
this machine's sessions point at the server.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import sqlite3
import ssl
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlsplit

CHUNK = 1 << 20
RETRIES = 6


class PushError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it would carry the bearer token to wherever
    the redirect points. A server that redirects is misconfigured — say so."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code,
                                     f"redirected to {newurl} — not followed "
                                     "(check the server URL)", headers, fp)


def open_url(req, *, timeout: float, context=None):
    """urlopen without redirects (the token must not travel to a new place)."""
    handlers = [_NoRedirect()]
    if context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    return urllib.request.build_opener(*handlers).open(req, timeout=timeout)


def base_url(url: str) -> str:
    """Accept the server root or its MCP endpoint."""
    url = url.strip().rstrip("/")
    if url.endswith("/mcp"):
        url = url[:-4]
    return url


def check_transport(url: str, *, insecure_lan: bool = False) -> None:
    """The token travels with every request: refuse plain http off-box."""
    parts = urlsplit(url)
    if parts.scheme == "https":
        return
    if parts.scheme != "http":
        raise PushError(f"not an http(s) URL: {url}")
    host = parts.hostname or ""
    try:
        loop = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loop = False
    if not loop and not insecure_lan:
        raise PushError(f"refusing to send the token over plain http to {host}: "
                        "use https, or --insecure-lan on a network you trust")


def read_token(token_file: str | None = None) -> str:
    if token_file:
        tok = Path(token_file).expanduser().read_text().strip()
    else:
        tok = os.environ.get("FORNIXDB_TOKEN", "").strip()
    if not tok:
        raise PushError("no token: set FORNIXDB_TOKEN or pass --token-file")
    return tok


def snapshot(conn: sqlite3.Connection, dest_dir: Path) -> Path:
    """Write a consistent single-file copy of the open store to dest_dir.
    The store is given a stable identity first (in the real store, not just
    the copy) so the server recognizes this store on every later push."""
    from .merge import store_uuid
    from .tiers import fold_cold
    store_uuid(conn)
    fd, name = tempfile.mkstemp(prefix="fornixdb-push-", suffix=".db", dir=dest_dir)
    os.close(fd)
    out = sqlite3.connect(name)
    try:
        conn.backup(out)
        fold_cold(out, conn.execute("PRAGMA database_list").fetchone()[2])
        out.execute("PRAGMA journal_mode = DELETE")    # one self-contained file
    finally:
        out.close()
    os.chmod(name, 0o600)
    return Path(name)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


class _Client:
    def __init__(self, base: str, token: str, ca_file: str | None = None,
                 timeout: float = 120.0, sleep=time.sleep):
        self.base = base
        self.token = token
        self.timeout = timeout
        self.ctx = ssl.create_default_context(cafile=ca_file) if ca_file else None
        self.sleep = sleep

    def call(self, path: str, body: bytes, ctype: str) -> tuple[int, dict]:
        """POST with retries on transient failures. Returns (status, json)
        for any answer the server actually gave."""
        delay = 1.0
        for attempt in range(RETRIES):
            req = urllib.request.Request(
                self.base + path, data=body, method="POST",
                headers={"Authorization": f"Bearer {self.token}",
                         "Content-Type": ctype, "Accept": "application/json"})
            try:
                with open_url(req, timeout=self.timeout, context=self.ctx) as r:
                    return r.status, _json(r.read())
            except urllib.error.HTTPError as e:
                payload = _json(e.read())
                if e.code == 429 or e.code >= 500:
                    wait = _retry_after(e) or delay
                else:
                    return e.code, payload
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                if isinstance(getattr(e, "reason", None), ssl.SSLError) or \
                        isinstance(e, ssl.SSLCertVerificationError):
                    raise PushError(f"TLS failed: {getattr(e, 'reason', e)} "
                                    "(a private certificate needs --ca-file)") from e
                wait = delay
            if attempt == RETRIES - 1:
                break
            self.sleep(min(wait, 60))
            delay = min(delay * 2, 30)
        raise PushError(f"server unreachable after {RETRIES} tries: {self.base}{path}")


def _json(raw: bytes) -> dict:
    try:
        d = json.loads(raw or b"{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def _retry_after(e) -> float:
    try:
        return float(e.headers.get("Retry-After", ""))
    except (TypeError, ValueError):
        return 0.0


def push(conn: sqlite3.Connection, url: str, token: str, *, label: str | None = None,
         dry_run: bool = False, ca_file: str | None = None, insecure_lan: bool = False,
         work_dir: Path | None = None, progress=None, sleep=time.sleep) -> dict:
    """Snapshot, upload, commit. Returns the server's merge result:
    {"report": [lines], "counts": {...}}."""
    base = base_url(url)
    check_transport(base, insecure_lan=insecure_lan)
    cli = _Client(base, token, ca_file, sleep=sleep)
    snap = snapshot(conn, work_dir or Path(tempfile.gettempdir()))
    try:
        size, digest = snap.stat().st_size, sha256_file(snap)
        st, r = cli.call("/admin/import/start",
                         json.dumps({"size": size, "sha256": digest}).encode(),
                         "application/json")
        _ok(st, r, "start")
        uid, sent = r["id"], int(r.get("received", 0))
        chunk = min(CHUNK, int(r.get("chunk_max", CHUNK)))
        if progress:
            progress(sent, size)
        with open(snap, "rb") as f:
            while sent < size:
                f.seek(sent)
                data = f.read(chunk)
                st, r = cli.call(f"/admin/import/chunk?id={quote(uid)}&offset={sent}",
                                 data, "application/octet-stream")
                if st == 409 and "received" in r:       # resync to the server's view
                    sent = int(r["received"])
                    continue
                _ok(st, r, "upload")
                sent = int(r["received"])
                if progress:
                    progress(sent, size)
        body = {"id": uid, "dry_run": dry_run}
        if label:
            body["label"] = label
        st, r = cli.call("/admin/import/commit", json.dumps(body).encode(),
                         "application/json")
        _ok(st, r, "merge")
        return r
    finally:
        snap.unlink(missing_ok=True)


def _ok(status: int, r: dict, step: str) -> None:
    if status == 200:
        return
    why = r.get("error") or f"HTTP {status}"
    if status == 401:
        why = f"token refused ({why})"
    elif status == 403:
        why = "this token lacks the owner-admin scope" \
            if why == "insufficient_scope" else why
    raise PushError(f"{step} failed: {why}")


def mark_pushed(conn: sqlite3.Connection, url: str, *, freeze: bool) -> None:
    """Record where this store went; optionally make it read-only."""
    rows = [("pushed_to", base_url(url)),
            ("pushed_at", time.strftime("%Y-%m-%dT%H:%M:%S"))]
    if freeze:
        rows.append(("frozen", "on"))
    for k, v in rows:
        conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (k, v))
    conn.commit()
