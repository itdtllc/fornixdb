"""Local-first sync: every machine keeps its own store and sends what it learns
to a FornixDB server.

    fornixdb sync set --to https://memory.example.com --token-file ~/token
    fornixdb sync              # send what changed here, take corrections back
    fornixdb recall --hosted "..."     # ask the server's store
    fornixdb sync status
    fornixdb sync off

Two modes, chosen per store:
  * PUSH (the default for `sync set`): memories go up and are not copied down.
    A machine's recall stays about its own work, and other projects' memories
    never land on it. One thing does come back: a CORRECTION, when a memory
    this store holds was superseded on the server (or its reminder delivered
    elsewhere). The replacement comes with it, because "that is outdated"
    without the new fact would leave the machine knowing less.
    The INBOX adds one more, with nothing to set up: notes an assistant
    connected to the server left for this machine. The server names the topic
    after the machine's token (`laptop` gets `for-laptop`). Everything else
    stays on the server, and `sync set --no-inbox` turns the inbox off.
  * BOTH (`sync set --two-way`): everything on the server is fetched too, so
    every machine holds every memory. A store set up before modes existed has
    none recorded and keeps syncing both ways.

Nothing here runs unless `sync set` was used on a store. A store that never
syncs gains no tables, no triggers and no network traffic: local-only use is
exactly what it was.

How it works:
  * Writes and recall stay LOCAL, always. Offline is the normal case, not an
    error: the laptop on a plane recalls and remembers as usual.
  * `sync set` adds a small change journal to the store (`sync_journal`, kept
    by triggers): which memories were added, superseded, linked, tagged, given
    feedback or had a reminder delivered. It is seeded with every memory the
    store already has, so the first sync sends the whole store.
  * A sync sends the journaled memories to the server as a small store file
    (chunked, resumable, checksummed), which the server merges exactly as
    `fornixdb merge` does: ids remapped, history kept, safe to repeat. Then it
    fetches what changed on the server since the last sync (corrections only,
    in push mode), page by page, and merges each page here the same way.
  * Each side remembers where every merged row came from (`merge_origin`), and
    a row that comes back to the machine that wrote it is recognised by its
    content, so nothing is ever stored twice.
  * Sync runs in the background at the end of a Claude Code session and, at
    most every SYNC_INTERVAL seconds, when a prompt is recalled. Hooks never
    wait for the network.

What does not travel: usage counters (recall counts, salience), which describe
how THIS machine uses a memory; edits made in place (`set-gist`); pruned
rows; jots. Supersede, links, topics, feedback and reminder delivery do.

The token (memory.read + memory.write) lives in ~/.fornixdb/sync.json, keyed by
the store's path, never inside the store, so a copy of the store never carries
it.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

from .push import CHUNK, PushError, _Client, _ok, base_url, check_transport, open_url, \
    sha256_file

SYNC_INTERVAL = 600            # the prompt hook syncs at most this often (seconds)
PULL_PAGE = 2000               # journal entries per fetched page
HELD_MAX = 50_000              # fetched rows whose corrections are asked for
MODES = ("push", "both")
INBOX_MAX = 20                 # topics, and writers, one inbox may name
DIRECT_SOURCE = "mcp-http"     # memory.source of what a client wrote on the server itself
LOCK_STALE = 15 * 60           # a sync lock older than this is abandoned

# ------------------------------------------------------------------ journal

_JOURNAL = """
CREATE TABLE IF NOT EXISTS sync_journal (
    seq       INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id INTEGER NOT NULL,
    what      TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS sync_j_memory AFTER INSERT ON memory BEGIN
    INSERT INTO sync_journal(memory_id, what) VALUES (new.id, 'memory');
END;
CREATE TRIGGER IF NOT EXISTS sync_j_supersede
AFTER UPDATE OF superseded_by ON memory WHEN new.superseded_by IS NOT NULL BEGIN
    INSERT INTO sync_journal(memory_id, what) VALUES (new.id, 'supersede');
END;
CREATE TRIGGER IF NOT EXISTS sync_j_link AFTER INSERT ON memory_link BEGIN
    INSERT INTO sync_journal(memory_id, what) VALUES (new.memory_id, 'link');
END;
CREATE TRIGGER IF NOT EXISTS sync_j_topic AFTER INSERT ON memory_topic BEGIN
    INSERT INTO sync_journal(memory_id, what) VALUES (new.memory_id, 'topic');
END;
CREATE TRIGGER IF NOT EXISTS sync_j_feedback AFTER INSERT ON recall_feedback BEGIN
    INSERT INTO sync_journal(memory_id, what) VALUES (new.memory_id, 'feedback');
END;
CREATE TRIGGER IF NOT EXISTS sync_j_reminder
AFTER UPDATE OF delivered_at ON prospective WHEN new.delivered_at IS NOT NULL BEGIN
    INSERT INTO sync_journal(memory_id, what) VALUES (new.memory_id, 'reminder');
END;
"""
_TRIGGERS = ("sync_j_memory", "sync_j_supersede", "sync_j_link", "sync_j_topic",
             "sync_j_feedback", "sync_j_reminder")


def has_journal(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                        "AND name = 'sync_journal'").fetchone() is not None


def enable_journal(conn: sqlite3.Connection) -> int:
    """Install the change journal. The first time, every memory already in
    the store is journaled, so the first sync carries all of it. Returns how
    many memories were seeded (0 when the journal was already there)."""
    fresh = not has_journal(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        for stmt in _split(_JOURNAL):      # one by one: executescript would commit
            conn.execute(stmt)
        n = 0
        if fresh:
            n = conn.execute("INSERT INTO sync_journal(memory_id, what) "
                             "SELECT id, 'memory' FROM memory ORDER BY id").rowcount
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return n


def disable_journal(conn: sqlite3.Connection) -> None:
    with conn:
        for t in _TRIGGERS:
            conn.execute(f"DROP TRIGGER IF EXISTS {t}")
        conn.execute("DROP TABLE IF EXISTS sync_journal")


def _split(script: str) -> list[str]:
    """Statements of a script whose triggers contain inner semicolons."""
    out, buf = [], []
    for line in script.strip().splitlines():
        buf.append(line)
        joined = "\n".join(buf).strip()
        if joined.endswith(";") and (not joined.upper().startswith("CREATE TRIGGER")
                                     or joined.upper().endswith("END;")):
            out.append(joined)
            buf = []
    return out


def journal_max(conn: sqlite3.Connection) -> int:
    if not has_journal(conn):
        return 0
    return int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM sync_journal").fetchone()[0])


# ------------------------------------------------------------------- deltas

def build_delta(conn: sqlite3.Connection, ids, dest: Path, *,
                closed: bool = False, origins: dict | None = None) -> dict:
    """Write the memories `ids` (and every row they point at) to a new store
    file at `dest`, keeping their ids and this store's identity, so `merge`
    on the other side maps them exactly as it maps a whole store. Returns
    counts.

    `closed` writes exactly `ids`: no linked rows and no project labels, so a
    push-only machine is never sent a memory it has no claim to. `origins`
    ({id: (store, row)}) records which rows came from the receiving store."""
    from .db import _setup
    from .merge import store_uuid
    uid = store_uuid(conn)                 # may write: before the read snapshot
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")              # one consistent view of the source
    try:
        return _build_delta(conn, ids, dest, uid, _setup, closed, origins or {})
    finally:
        if own:
            conn.rollback()


def _build_delta(conn, ids, dest: Path, uid: str, _setup, closed: bool,
                 origins: dict) -> dict:
    ids = {int(i) for i in ids}
    if ids:
        have = set()
        for chunk in _chunks(sorted(ids)):
            have |= {r[0] for r in conn.execute(
                f"SELECT id FROM memory WHERE id IN ({_q(chunk)})", chunk)}
        ids = have                        # pruned rows are simply gone
    refs = set()
    for chunk in ([] if closed else _chunks(sorted(ids))):
        q = _q(chunk)
        refs |= {r[0] for r in conn.execute(
            f"SELECT superseded_by FROM memory WHERE id IN ({q}) "
            f"AND superseded_by IS NOT NULL", chunk)}
        for r in conn.execute(f"SELECT memory_id, related_id FROM memory_link "
                              f"WHERE memory_id IN ({q}) OR related_id IN ({q})",
                              chunk + chunk):
            refs.update(r)
    rows = sorted(ids | refs)

    # a plain connection: a delta is a transfer file, not a store of this
    # machine's, so it is never registered or announced
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    out = sqlite3.connect(str(dest))
    out.row_factory = sqlite3.Row
    _setup(out)
    try:
        out.execute("INSERT INTO meta(key, value) VALUES ('store_uuid', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (uid,))
        al = conn.execute("SELECT value FROM meta WHERE key = 'project_aliases'").fetchone()
        if al and not closed:
            out.execute("INSERT INTO meta(key, value) VALUES ('project_aliases', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (al[0],))
        cols = [c for c in _cols(conn, "memory") if c in set(_cols(out, "memory"))]
        ins = f"INSERT INTO memory ({', '.join(cols)}) VALUES ({_q(cols)})"
        sel = f"SELECT {', '.join(cols)} FROM memory WHERE id IN "
        # superseded_by may point at a row outside the delta: insert without
        # foreign-key enforcement (merge remaps it, or leaves it unset)
        out.execute("PRAGMA foreign_keys = OFF")
        sessions = set()
        for chunk in _chunks(rows):
            for r in conn.execute(sel + f"({_q(chunk)})", chunk):
                out.execute(ins, tuple(r))
            sessions |= {r[0] for r in conn.execute(
                f"SELECT DISTINCT session_id FROM memory WHERE id IN ({_q(chunk)}) "
                f"AND session_id IS NOT NULL", chunk)}
        n_links = 0
        for chunk in _chunks(sorted(ids)):
            q = _q(chunk)
            for r in conn.execute(f"SELECT tp.name, mt.memory_id FROM memory_topic mt "
                                  f"JOIN topic tp ON tp.id = mt.topic_id "
                                  f"WHERE mt.memory_id IN ({q})", chunk):
                out.execute("INSERT OR IGNORE INTO topic(name) VALUES (?)", (r[0],))
                out.execute("INSERT OR IGNORE INTO memory_topic(memory_id, topic_id) "
                            "SELECT ?, id FROM topic WHERE name = ?", (r[1], r[0]))
            for r in conn.execute(f"SELECT memory_id, related_id, relation FROM memory_link "
                                  f"WHERE memory_id IN ({q}) OR related_id IN ({q})",
                                  chunk + chunk):
                if closed and not (r[0] in ids and r[1] in ids):
                    continue
                n_links += out.execute("INSERT OR IGNORE INTO memory_link VALUES (?, ?, ?)",
                                       tuple(r)).rowcount
            for r in conn.execute(f"SELECT memory_id, query, model, vector, created, "
                                  f"retracted FROM recall_feedback WHERE memory_id IN ({q})",
                                  chunk):
                out.execute("INSERT OR IGNORE INTO recall_feedback(memory_id, query, model, "
                            "vector, created, retracted) VALUES (?, ?, ?, ?, ?, ?)", tuple(r))
            for r in conn.execute(f"SELECT memory_id, chunk, model, dim, vector FROM embedding "
                                  f"WHERE memory_id IN ({q})", chunk):
                out.execute("INSERT OR IGNORE INTO embedding(memory_id, chunk, model, dim, "
                            "vector) VALUES (?, ?, ?, ?, ?)", tuple(r))
            for r in conn.execute(f"SELECT memory_id, model, dim, vector FROM modal_embedding "
                                  f"WHERE memory_id IN ({q})", chunk):
                out.execute("INSERT OR IGNORE INTO modal_embedding(memory_id, model, dim, "
                            "vector) VALUES (?, ?, ?, ?)", tuple(r))
            for r in conn.execute(f"SELECT memory_id, due, delivered_at, urgent, deliveries, "
                                  f"last_delivery FROM prospective WHERE memory_id IN ({q})",
                                  chunk):
                out.execute("INSERT OR IGNORE INTO prospective(memory_id, due, delivered_at, "
                            "urgent, deliveries, last_delivery) VALUES (?, ?, ?, ?, ?, ?)",
                            tuple(r))
        for sid in sorted(sessions):
            r = conn.execute("SELECT id, project, started, ended, source, source_ref "
                             "FROM session WHERE id = ?", (sid,)).fetchone()
            if r:
                out.execute("INSERT OR IGNORE INTO session VALUES (?, ?, ?, ?, ?, ?)",
                            tuple(r))
        for mid, (store, row) in origins.items():
            if mid in ids:
                out.execute("INSERT OR IGNORE INTO merge_origin(source_store, source_row, "
                            "memory_id) VALUES (?, ?, ?)", (store, row, mid))
        out.commit()
        out.execute("PRAGMA journal_mode = DELETE")      # one self-contained file
    finally:
        out.close()
    for side in ("-wal", "-shm"):
        Path(str(dest) + side).unlink(missing_ok=True)
    return {"memories": len(ids), "referenced": len(refs - ids), "links": n_links}


def server_page(conn: sqlite3.Connection, since: int, dest: Path,
                limit: int = PULL_PAGE) -> dict:
    """One page of what changed on this (server) store after journal entry
    `since`, written to `dest`. Returns {next, more, memories}."""
    rows = conn.execute("SELECT seq, memory_id FROM sync_journal WHERE seq > ? "
                        "ORDER BY seq LIMIT ?", (int(since), int(limit))).fetchall()
    nxt = rows[-1][0] if rows else int(since)
    more = conn.execute("SELECT 1 FROM sync_journal WHERE seq > ? LIMIT 1",
                        (nxt,)).fetchone() is not None
    counts = build_delta(conn, {r[1] for r in rows}, dest)
    return {"next": nxt, "more": more, "memories": counts["memories"]}


def clean_inbox(raw) -> dict | None:
    """An inbox setting in its one canonical form, or None when it names no
    topic. Raises ValueError on anything that isn't {topics: [str], from: [str]},
    plus `direct: true` for one that takes only notes written on the server."""
    if not raw:
        return None
    if not isinstance(raw, dict):
        raise ValueError("inbox must be an object")
    out = {}
    for key in ("topics", "from"):
        vals = raw.get(key) or []
        if not (isinstance(vals, list) and len(vals) <= INBOX_MAX
                and all(isinstance(v, str) for v in vals)):
            raise ValueError(f"inbox {key} must be a list of at most {INBOX_MAX} strings")
        out[key] = sorted({v.strip().lower() for v in vals if v.strip()})
    if not out["topics"]:
        if out["from"]:
            raise ValueError("inbox needs at least one topic")
        return None
    if raw.get("direct") is True:
        out["direct"] = True
    return out


def auto_topic(name: str | None) -> str | None:
    """The inbox topic of the client the owner named `name`: "Studio PC" gets
    for-studio-pc. None when the name has nothing to make one from."""
    import re
    slug = re.sub(r"[\W_]+", "-", (name or "").lower()).strip("-")
    return f"for-{slug}" if slug else None


def _addressed(conn: sqlite3.Connection, inbox: dict | None) -> set:
    """Live memories that carry an inbox topic, from a writer it accepts. A
    `direct` inbox takes what a client wrote on the server itself, whatever that
    client is called, and never what another machine synced up. The mark is the
    row's source, not merge_origin: a machine that sends a delivered note back
    up gives it an origin too."""
    if not inbox:
        return set()
    # names are compared here, not in SQL: SQLite's lower() is ASCII-only
    tids = [r[0] for r in conn.execute("SELECT id, name FROM topic")
            if r[1].strip().lower() in inbox["topics"]]
    out = set()
    for chunk in _chunks(tids):
        for mid, writer, source in conn.execute(
                f"SELECT m.id, m.writer, m.source FROM memory m JOIN memory_topic mt "
                f"ON mt.memory_id = m.id WHERE m.superseded_by IS NULL "
                f"AND mt.topic_id IN ({_q(chunk)})", chunk):
            if inbox.get("direct") and source != DIRECT_SOURCE:
                continue
            if not inbox["from"] or (writer or "").strip().lower() in inbox["from"]:
                out.add(mid)
    return out


def corrections_page(conn: sqlite3.Connection, since: int, client: str, held,
                     dest: Path, limit: int = PULL_PAGE, inbox: dict | None = None) -> dict:
    """One page of corrections, for a push-only machine whose store is `client`:
    memories it sent (or lists in `held`, by this store's ids) that were
    superseded or whose reminder was delivered after journal entry `since`.
    Each comes with the memories that replaced it, to the end of the chain.
    With `inbox`, new memories addressed to that machine come too. Nothing else
    does. Returns {next, more, memories}."""
    top = journal_max(conn)
    own = {r[1]: (client, r[0]) for r in conn.execute(
        "SELECT source_row, memory_id FROM merge_origin WHERE source_store = ?",
        (client,))}
    theirs = set(own) | {int(h) for h in held}
    # a topic can be added after the memory was written, so either entry counts
    mail = _addressed(conn, inbox) - set(own)
    hits = [(r[0], r[1]) for r in conn.execute(
        "SELECT seq, memory_id, what FROM sync_journal WHERE seq > ? AND seq <= ? "
        "AND what IN ('supersede', 'reminder', 'memory', 'topic') ORDER BY seq",
        (int(since), top))
        if (r[1] in mail if r[2] in ("memory", "topic") else r[1] in theirs)]
    more = len(hits) > limit
    hits = hits[:limit]
    nxt = hits[-1][0] if more else max(top, int(since))
    ids = _with_successors(conn, {h[1] for h in hits})
    counts = build_delta(conn, ids, dest, closed=True, origins=own)
    return {"next": nxt, "more": more, "memories": counts["memories"]}


def _with_successors(conn, ids: set) -> set:
    """`ids` plus every memory that supersedes one of them, to the newest."""
    out, todo = set(ids), set(ids)
    while todo:
        nxt = set()
        for chunk in _chunks(sorted(todo)):
            nxt |= {r[0] for r in conn.execute(
                f"SELECT superseded_by FROM memory WHERE id IN ({_q(chunk)}) "
                f"AND superseded_by IS NOT NULL", chunk)}
        todo = nxt - out
        out |= todo
    return out


def apply_corrections(conn: sqlite3.Connection, delta: Path, server: str, *,
                      label: str, inbox: dict | None = None) -> dict:
    """Merge a corrections page into this store. Trusts the page only for rows
    this store already holds, their replacements, and memories that match this
    store's own `inbox`: anything else in it is dropped, so push-only stays
    push-only whatever the server sends."""
    from .merge import merge_stores, store_uuid
    here = {r[0] for r in conn.execute("SELECT id FROM memory")}
    d = sqlite3.connect(str(delta))
    try:
        mail = _addressed(d, inbox)
        # a row this store wrote is found by the id it had here, so an edit
        # made in place since can't turn it into a second copy
        known = {r[0]: r[1] for r in d.execute(
            "SELECT memory_id, source_row FROM merge_origin WHERE source_store = ?",
            (store_uuid(conn),)) if r[1] in here}
        sids = {r[0] for r in d.execute("SELECT id FROM memory")}
        for r in conn.execute("SELECT source_row, memory_id FROM merge_origin "
                              "WHERE source_store = ?", (server,)):
            if r[0] in sids:
                known[r[0]] = r[1]
        keep = _with_successors(d, set(known) | mail) & sids
        delivered = len(mail - set(known))
        for chunk in _chunks(sorted(sids - keep)):
            d.execute(f"DELETE FROM memory WHERE id IN ({_q(chunk)})", chunk)
        d.commit()
    finally:
        d.close()
    if not keep:
        return {"corrected": 0, "inserted": 0, "delivered": 0}
    with conn:
        conn.executemany("INSERT OR IGNORE INTO merge_origin(source_store, source_row, "
                         "memory_id) VALUES (?, ?, ?)",
                         [(server, sid, mid) for sid, mid in known.items()])

    def retired() -> int:
        return conn.execute("SELECT COUNT(*) FROM memory WHERE superseded_by "
                            "IS NOT NULL").fetchone()[0]
    before = retired()
    m = merge_stores(delta, conn, label=label, sync=True, keep_journal=False,
                     target_name="this store")
    return {"corrected": max(0, retired() - before), "inserted": m.inserted,
            "delivered": delivered}


def _held(conn, server: str) -> list[int]:
    """The server's ids of live rows this store got FROM it (an earlier two-way
    sync, or a replacement): the server can't know this machine holds them.
    Merge stamps a writer on every row it inserts; a row written here that the
    server sent back has none."""
    return [r[0] for r in conn.execute(
        "SELECT o.source_row FROM merge_origin o JOIN memory m ON m.id = o.memory_id "
        "WHERE o.source_store = ? AND m.writer IS NOT NULL AND m.superseded_by IS NULL "
        "ORDER BY o.source_row DESC LIMIT ?", (server, HELD_MAX))]


def _cols(conn, table) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def _q(seq) -> str:
    return ", ".join("?" for _ in seq)


def _chunks(seq, n: int = 400):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


# ------------------------------------------------------------------- config

def _home() -> Path:
    return Path(os.environ.get("FORNIXDB_HOME", "") or "~/.fornixdb").expanduser()


def config_path() -> Path:
    return Path(os.environ.get("FORNIXDB_SYNC_CONFIG", "")
                or _home() / "sync.json").expanduser()


def store_key(db_path) -> str:
    return os.path.normcase(str(Path(db_path).expanduser().resolve()))


def _load_all() -> dict:
    p = config_path()
    if not p.exists():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def load(db_path) -> dict | None:
    """This store's sync settings, or None when it does not sync."""
    if os.environ.get("FORNIXDB_SYNC", "").lower() in ("off", "0", "false"):
        return None
    return _load_all().get(store_key(db_path))


def mode(cfg: dict | None) -> str:
    """"push" or "both". Settings saved before modes existed name none: those
    stores were set up to sync both ways, and an upgrade must not change that."""
    m = (cfg or {}).get("mode")
    return m if m in MODES else "both"


def inbox(cfg: dict | None) -> dict | None:
    """The inbox set by hand for this store ({topics, from}), or None. Without
    one the automatic inbox applies (see `auto_inbox`). Only push mode has
    either: two-way already fetches everything."""
    if mode(cfg) != "push":
        return None
    try:
        return clean_inbox((cfg or {}).get("inbox"))
    except ValueError:
        return None


def auto_inbox(cfg: dict | None) -> bool:
    """True when this store takes the inbox the server names for it: push mode,
    no topic set by hand, and not turned off."""
    return (bool(cfg) and mode(cfg) == "push" and cfg.get("inbox") is not False
            and inbox(cfg) is None)


def current_inbox(conn: sqlite3.Connection, cfg: dict | None) -> dict | None:
    """The inbox in use. The automatic one is known once the store has synced."""
    if not auto_inbox(cfg):
        return inbox(cfg)
    try:
        box = clean_inbox(json.loads(_meta(conn, "sync_inbox") or "null"))
    except ValueError:
        return None
    return box if box and box.get("direct") else None     # else left from one set by hand


def set_mode(db_path, conn: sqlite3.Connection, new: str) -> bool:
    """Change an already syncing store's mode. True when it changed."""
    cfg = load(db_path)
    if not cfg or (cfg.get("mode") == new):
        return False
    was = mode(cfg)
    save(db_path, cfg["url"], cfg["token"], ca_file=cfg.get("ca_file"),
         insecure_lan=bool(cfg.get("insecure_lan")), mode=new)
    if new == "both" and was != "both":
        _set_meta(conn, sync_down_seq=0)     # fetch all that push mode left there
    return was != new


def save(db_path, url: str, token: str, *, ca_file: str | None = None,
         insecure_lan: bool = False, mode: str = "push",
         inbox: dict | str | None = None) -> Path:
    """Save this store's sync settings. `inbox` None keeps what it has, "auto"
    goes back to the automatic one, and an empty dict turns it off."""
    from .remote import _owner_only_write
    if mode not in MODES:
        raise ValueError(f"sync mode must be one of {MODES}")
    url = base_url(url)
    check_transport(url, insecure_lan=insecure_lan)
    allc = _load_all()
    d = {"url": url, "token": token, "mode": mode}
    if ca_file:
        d["ca_file"] = str(Path(ca_file).expanduser().resolve())
    if insecure_lan:
        d["insecure_lan"] = True
    if inbox is None:
        inbox = (allc.get(store_key(db_path)) or {}).get("inbox", "auto")
    if inbox != "auto":
        d["inbox"] = clean_inbox(inbox) or False        # False: turned off
    allc[store_key(db_path)] = d
    p = config_path()
    _owner_only_write(p, json.dumps(allc, indent=2) + "\n")
    return p


def forget(db_path) -> bool:
    from .remote import _owner_only_write
    allc = _load_all()
    if allc.pop(store_key(db_path), None) is None:
        return False
    p = config_path()
    if allc:
        _owner_only_write(p, json.dumps(allc, indent=2) + "\n")
    else:
        p.unlink(missing_ok=True)
    return True


def _meta(conn, key: str, default: str | None = None) -> str | None:
    r = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return r[0] if r else default


def _set_meta(conn, **kv) -> None:
    with conn:
        for k, v in kv.items():
            if v is None:
                conn.execute("DELETE FROM meta WHERE key = ?", (k,))
            else:
                conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) "
                             "DO UPDATE SET value = excluded.value", (k, str(v)))


# ------------------------------------------------------------------- client

class SyncError(RuntimeError):
    pass


class _SyncClient(_Client):
    def get(self, path: str, body: dict, *, raw: bool = False):
        """POST json, expecting json (or raw bytes + headers when raw)."""
        req = urllib.request.Request(
            self.base + path, data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": f"Bearer {self.token}",
                     "Content-Type": "application/json"})
        try:
            with open_url(req, timeout=self.timeout, context=self.ctx) as r:
                data = r.read()
                if raw:
                    return data, dict(r.headers)
                d = json.loads(data or b"{}")
                return d if isinstance(d, dict) else {}
        except urllib.error.HTTPError as e:
            try:
                why = json.loads(e.read() or b"{}").get("error", "")
            except ValueError:
                why = ""
            if e.code == 401:
                why = f"token refused ({why or 'unauthorized'})"
            elif e.code == 403:
                why = "this token lacks memory.read + memory.write"
            raise SyncError(f"{path}: {why or f'HTTP {e.code}'}") from e
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
            raise SyncError(f"server unreachable: {getattr(e, 'reason', e)}") from e


def _client(cfg: dict, timeout: float = 120.0) -> _SyncClient:
    return _SyncClient(cfg["url"], cfg["token"], cfg.get("ca_file"), timeout=timeout)


def run(conn: sqlite3.Connection, cfg: dict, *, work_dir: Path | None = None,
        progress=None) -> dict:
    """One sync: send this store's journaled changes, then fetch the server's
    (in push mode, only corrections to memories this store holds).
    Returns a report dict. Raises SyncError (nothing half-done: each step is
    one merge transaction and the cursors move only after it commits)."""
    from .merge import merge_stores, store_uuid
    if not has_journal(conn):
        raise SyncError("this store has no sync journal: run `fornixdb sync set` first")
    cli = _client(cfg)
    work = Path(work_dir or tempfile.gettempdir())
    info = cli.get("/sync/info", {})
    server = str(info.get("store_uuid") or "")
    mine = store_uuid(conn)
    if not server:
        raise SyncError("the server did not say which store it is")
    if server == mine:
        raise SyncError("the server's store has the same identity as this one (one is "
                        "a copy of the other); sync needs two different stores")
    if _meta(conn, "sync_server_uuid") not in (None, server):
        _set_meta(conn, sync_down_seq=0)          # a different server store: start over
    _set_meta(conn, sync_server_uuid=server)
    push_only = mode(cfg) == "push"
    rep = {"server": cli.base, "mode": mode(cfg), "sent": 0, "fetched": 0,
           "inserted": 0, "corrected": 0, "delivered": 0, "pages": 0}

    # ---- up: everything journaled so far
    top = journal_max(conn)
    ids = {r[0] for r in conn.execute("SELECT DISTINCT memory_id FROM sync_journal "
                                      "WHERE seq <= ?", (top,))}
    if ids:
        fd, name = tempfile.mkstemp(prefix="fornixdb-sync-", suffix=".db", dir=work)
        os.close(fd)
        delta = Path(name)
        delta.unlink()
        try:
            c = build_delta(conn, ids, delta)
            _upload(cli, delta, progress)
            with conn:
                conn.execute("DELETE FROM sync_journal WHERE seq <= ?", (top,))
            rep["sent"] = c["memories"]
        finally:
            delta.unlink(missing_ok=True)

    # ---- down: page by page from our cursor
    features = info.get("features") or ()
    box = inbox(cfg)
    named = info.get("inbox")               # the topic the server gives this machine
    if (auto_inbox(cfg) and "inbox" in features and isinstance(named, str)
            and named.startswith("for-")):
        box = clean_inbox({"topics": [named], "direct": True})
    rep["old_inbox"] = bool(box) and "inbox" not in features
    # The cursor only covers the inbox the server has been asked about so far.
    # A new or changed one (or a server that just learned about inboxes) starts
    # over, so notes left before then arrive too; merge skips what is here.
    asked = json.dumps(box, sort_keys=True) if box and not rep["old_inbox"] else None
    if asked != _meta(conn, "sync_inbox"):
        _set_meta(conn, sync_inbox=asked, **({"sync_down_seq": 0} if asked else {}))
    since = int(_meta(conn, "sync_down_seq", "0") or 0)
    label = (info.get("label") or cli.base.split("//")[-1])[:100]
    path, body = "/sync/pull", {"limit": PULL_PAGE, "store": mine}
    # An older server can only send everything, which is exactly what push mode
    # is there to avoid: skip the fetch, leave the cursor, and say so.
    rep["old_server"] = push_only and "corrections" not in features
    if push_only:
        path = "/sync/corrections"
        if asked:
            body["inbox"] = box
    while not rep["old_server"]:
        if push_only:
            body["held"] = _held(conn, server)     # each page may have added some
        data, headers = cli.get(path, {**body, "since": since}, raw=True)
        nxt = int(headers.get("X-Sync-Next", since))
        more = headers.get("X-Sync-More") == "1"
        if data[:16] == b"SQLite format 3\x00":
            fd, name = tempfile.mkstemp(prefix="fornixdb-pull-", suffix=".db", dir=work)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            try:
                if push_only:
                    c = apply_corrections(conn, Path(name), server, label=label,
                                          inbox=box)
                    rep["corrected"] += c["corrected"]
                    rep["delivered"] += c["delivered"]
                    rep["inserted"] += c["inserted"]
                else:
                    m = merge_stores(name, conn, label=label, sync=True,
                                     keep_journal=False, target_name="this store")
                    rep["fetched"] += m.memories
                    rep["inserted"] += m.inserted
            finally:
                Path(name).unlink(missing_ok=True)
        rep["pages"] += 1
        since = nxt
        _set_meta(conn, sync_down_seq=since)
        if not more:
            break
    _set_meta(conn, sync_last=time.strftime("%Y-%m-%dT%H:%M:%S"), sync_last_error=None)
    return rep


def _upload(cli: _SyncClient, path: Path, progress=None) -> dict:
    size, digest = path.stat().st_size, sha256_file(path)
    try:
        st, r = cli.call("/sync/push/start",
                         json.dumps({"size": size, "sha256": digest}).encode(),
                         "application/json")
        _ok(st, r, "sync start")
        uid, sent = r["id"], int(r.get("received", 0))
        chunk = min(CHUNK, int(r.get("chunk_max", CHUNK)))
        with open(path, "rb") as f:
            while sent < size:
                f.seek(sent)
                st, r = cli.call(f"/sync/push/chunk?id={quote(uid)}&offset={sent}",
                                 f.read(chunk), "application/octet-stream")
                if st == 409 and "received" in r:
                    sent = int(r["received"])
                    continue
                _ok(st, r, "sync upload")
                sent = int(r["received"])
                if progress:
                    progress(sent, size)
        st, r = cli.call("/sync/push/commit", json.dumps({"id": uid}).encode(),
                         "application/json")
        _ok(st, r, "sync merge")
        return r
    except PushError as e:
        raise SyncError(str(e).replace("owner-admin", "memory.write")) from e


def hosted_hint(conn: sqlite3.Connection) -> str | None:
    """One line for a session start: where the memories this store does NOT
    hold are. None unless the store syncs in push mode."""
    try:
        dbfile = next((f for _, n, f in conn.execute("PRAGMA database_list")
                       if n == "main" and f), None)
        cfg = load(dbfile) if dbfile else None
    except Exception:
        return None
    if not cfg or mode(cfg) != "push":
        return None
    hint = ("This store holds this machine's memories. Other machines' and web "
            "clients' are on the hosted store: when nothing here answers, or the "
            "work was done elsewhere, run `fornixdb recall --hosted \"...\"`.")
    box = current_inbox(conn, cfg)
    if box:
        hint += (" Notes left for this machine arrive here with the topic "
                 + " or ".join(box["topics"]) + ".")
    return hint


def status(conn: sqlite3.Connection, db_path) -> dict:
    cfg = load(db_path)
    pending = 0
    if has_journal(conn):
        pending = conn.execute("SELECT COUNT(DISTINCT memory_id) FROM sync_journal"
                               ).fetchone()[0]
    return {"configured": bool(cfg), "url": (cfg or {}).get("url"), "mode": mode(cfg),
            "inbox": current_inbox(conn, cfg), "auto_inbox": auto_inbox(cfg),
            "journal": has_journal(conn), "pending": pending,
            "last": _meta(conn, "sync_last"), "last_error": _meta(conn, "sync_last_error"),
            "down_seq": int(_meta(conn, "sync_down_seq", "0") or 0)}


# --------------------------------------------------------------- background

def _lock_path(db_path) -> Path:
    h = hashlib.sha256(store_key(db_path).encode()).hexdigest()[:16]
    return config_path().with_name(f"sync-{h}.lock")


def acquire_lock(db_path) -> Path | None:
    """One sync per store at a time. None when another is running."""
    p = _lock_path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    for _ in range(2):
        try:
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(f"{os.getpid()} {time.time()}\n")
            return p
        except FileExistsError:
            try:
                if time.time() - p.stat().st_mtime > LOCK_STALE:
                    p.unlink(missing_ok=True)
                    continue
            except OSError:
                continue
            return None
    return None


def due(conn: sqlite3.Connection, interval: float = SYNC_INTERVAL) -> bool:
    last = _meta(conn, "sync_last_try")
    try:
        return last is None or time.time() - float(last) >= interval
    except ValueError:
        return True


def spawn_background(db_path, conn: sqlite3.Connection | None = None) -> bool:
    """Start `fornixdb sync --quiet` detached, so a hook never waits on the
    network. Returns False when this store does not sync."""
    if not load(db_path):
        return False
    if conn is not None:
        _set_meta(conn, sync_last_try=time.time())
    cmd = [sys.executable, "-m", "fornixdb", "--db", str(db_path), "sync", "--quiet"]
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
          "stderr": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        kw["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0x8)
                               | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
                               | getattr(subprocess, "CREATE_NO_WINDOW", 0x8000000))
    else:
        kw["start_new_session"] = True
    try:
        subprocess.Popen(cmd, **kw)
    except OSError:
        return False
    return True


def maybe_background(db_path, conn: sqlite3.Connection, *, interval: float = SYNC_INTERVAL,
                     force: bool = False) -> bool:
    """For hooks: start a background sync if this store syncs and one is due
    (or `force`). A store that does not sync costs one missing-file check."""
    try:
        from .db import default_db_path
        path = Path(db_path).expanduser() if db_path else default_db_path()
        if not load(path):
            return False
        if not force and not due(conn, interval):
            return False
        return spawn_background(path, conn)
    except Exception:
        return False             # never let sync trouble reach a hook
