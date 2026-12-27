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
    A replacement another MACHINE wrote stays on the server; the memory here is
    then marked as having a newer version there.
    The INBOX adds one more, with nothing to set up: notes an assistant
    connected to the server left for this machine (origin.py decides which). The server names the topic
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
rows; jots. Supersede, links and their removal, topics, feedback and reminder
delivery do.

The token (memory.read + memory.write) lives in ~/.fornixdb/sync.json, keyed by
the store's path, never inside the store, so a copy of the store never carries
it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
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
AFTER UPDATE OF superseded_by, superseded_time ON memory
WHEN new.superseded_by IS NOT NULL
  OR (new.superseded_time IS NOT NULL AND old.superseded_time IS NULL) BEGIN
    INSERT INTO sync_journal(memory_id, what) VALUES (new.id, 'supersede');
END;
CREATE TRIGGER IF NOT EXISTS sync_j_link AFTER INSERT ON memory_link BEGIN
    INSERT INTO sync_journal(memory_id, what)
        VALUES (new.memory_id, 'link:' || new.related_id || ':' || new.relation);
END;
CREATE TRIGGER IF NOT EXISTS sync_j_topic AFTER INSERT ON memory_topic BEGIN
    INSERT INTO sync_journal(memory_id, what) VALUES (new.memory_id, 'topic');
END;
CREATE TRIGGER IF NOT EXISTS sync_j_feedback AFTER INSERT ON recall_feedback BEGIN
    INSERT INTO sync_journal(memory_id, what) VALUES (new.memory_id, 'feedback');
END;
CREATE TRIGGER IF NOT EXISTS sync_j_untag AFTER DELETE ON memory_topic BEGIN
    INSERT INTO sync_journal(memory_id, what)
        SELECT old.memory_id, 'untag:' || name FROM topic WHERE id = old.topic_id;
END;
CREATE TRIGGER IF NOT EXISTS sync_j_unlink AFTER DELETE ON memory_link
WHEN EXISTS (SELECT 1 FROM memory WHERE id = old.memory_id)
 AND EXISTS (SELECT 1 FROM memory WHERE id = old.related_id) BEGIN
    INSERT INTO sync_journal(memory_id, what)
        VALUES (old.memory_id, 'unlink:' || old.related_id || ':' || old.relation);
END;
CREATE TRIGGER IF NOT EXISTS sync_j_retract
AFTER UPDATE OF retracted ON recall_feedback WHEN new.retracted IS NOT old.retracted BEGIN
    INSERT INTO sync_journal(memory_id, what) VALUES (new.memory_id, 'feedback');
END;
CREATE TRIGGER IF NOT EXISTS sync_j_reminder
AFTER UPDATE OF delivered_at ON prospective WHEN new.delivered_at IS NOT NULL BEGIN
    INSERT INTO sync_journal(memory_id, what) VALUES (new.memory_id, 'reminder');
END;
"""
_TRIGGERS = ("sync_j_memory", "sync_j_supersede", "sync_j_link", "sync_j_topic",
             "sync_j_feedback", "sync_j_untag", "sync_j_unlink", "sync_j_retract",
             "sync_j_reminder")


def has_journal(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                        "AND name = 'sync_journal'").fetchone() is not None


def enable_journal(conn: sqlite3.Connection) -> int:
    """Install the change journal. The first time, every memory already in
    the store is journaled, so the first sync carries all of it. Returns how
    many memories were seeded (0 when the journal was already there).

    A journal made before 1.16.0 missed every "forget" (retired, with nothing
    in its place): it is brought up to date, and what was forgotten until now
    is journaled."""
    fresh = not has_journal(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not fresh and _misses_forgets(conn):
            conn.execute("DROP TRIGGER IF EXISTS sync_j_supersede")
            _journal_forgotten(conn)
        if not fresh and _links_unnamed(conn):
            conn.execute("DROP TRIGGER IF EXISTS sync_j_link")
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


def _outdated(conn: sqlite3.Connection) -> bool:
    """Was this journal made by a version that did not record all of it?"""
    have = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger'")}
    return _misses_forgets(conn) or _links_unnamed(conn) or not set(_TRIGGERS) <= have


def _misses_forgets(conn: sqlite3.Connection) -> bool:
    r = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'trigger' "
                     "AND name = 'sync_j_supersede'").fetchone()
    return r is None or "superseded_time" not in r[0]


def _links_unnamed(conn: sqlite3.Connection) -> bool:
    """A journal made before links could be removed says only that a memory got
    one, not which."""
    r = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'trigger' "
                     "AND name = 'sync_j_link'").fetchone()
    return r is None or "'link:'" not in r[0]


def _journal_forgotten(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO sync_journal(memory_id, what) SELECT id, 'supersede' "
                 "FROM memory WHERE superseded_by IS NULL AND superseded_time IS NOT NULL "
                 "ORDER BY id")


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


def journal_mark(conn: sqlite3.Connection, seq: int) -> str | None:
    """What journal entry `seq` was about, as a short code. A store put back from
    a backup gives the same numbers to other entries, and the code tells. None
    when there is no such entry or its memory was pruned, also when a newer memory
    has been given that one's number: nothing to compare."""
    r = conn.execute("SELECT j.memory_id, j.what, m.recorded_time FROM sync_journal j "
                     "JOIN memory m ON m.id = j.memory_id WHERE j.seq = ? AND NOT EXISTS "
                     "(SELECT 1 FROM sync_journal n WHERE n.memory_id = j.memory_id "
                     "AND n.what = 'memory' AND n.seq > j.seq)",
                     (int(seq),)).fetchone()
    return hashlib.sha256("\x1f".join(map(str, r)).encode()).hexdigest()[:16] if r else None


def journal_state(conn: sqlite3.Connection, seq: int | None = None) -> dict:
    """What a computer needs to notice, next time, that this store went back to a
    backup: the last entry number ever given out (entries already sent on to
    another server are gone) and the mark of entry `seq`, or of that last one."""
    r = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'sync_journal'").fetchone()
    top = int(r[0]) if r else 0
    return {"top": top, "mark": journal_mark(conn, top if seq is None else seq)}


def journal_max(conn: sqlite3.Connection) -> int:
    if not has_journal(conn):
        return 0
    return int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM sync_journal").fetchone()[0])


# ------------------------------------------------------------------- deltas

def build_delta(conn: sqlite3.Connection, ids, dest: Path, *,
                closed: bool = False, origins: dict | None = None,
                topics: dict | None = None, untag: dict | None = None,
                unlink: set | None = None, linked: set | None = None,
                read: int = 0, unlink_read: dict | None = None) -> dict:
    """Write the memories `ids` (and every row they point at) to a new store
    file at `dest`, keeping their ids and this store's identity, so `merge`
    on the other side maps them exactly as it maps a whole store. Returns
    counts.

    `closed` writes exactly `ids`: no linked rows and no project labels, so a
    push-only machine is never sent a memory it has no claim to. `origins`
    ({id: (store, row)}) records which rows came from the receiving store.
    `topics` ({id: [name]}) replaces the rows' own topics and leaves feedback
    out: both can hold what other machines added. `untag` ({id: [name]}) are
    topics taken off since the last sync; one put back since is left out.
    `unlink` ({(id, related id, relation)}): links removed, likewise. `linked`,
    in the same form: links made here since the last sync. The others in the
    delta are only copies, which don't bring back one the receiver has removed.
    `read` is how far this store has read the receiver's journal: a link made
    before it heard of a removal doesn't undo that one either. `unlink_read`
    ({link: journal entry}) says the same for each removal: the receiver's last
    entry when this store first sent it. Sent again after a lost answer, it
    doesn't take back a link another store has made again since."""
    from .db import _setup
    from .merge import store_uuid
    uid = store_uuid(conn)                 # may write: before the read snapshot
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")              # one consistent view of the source
    try:
        return _build_delta(conn, ids, dest, uid, _setup, closed, origins, topics,
                            untag or {}, unlink or set(), linked or set(), read,
                            unlink_read or {})
    finally:
        if own:
            conn.rollback()


def _build_delta(conn, ids, dest: Path, uid: str, _setup, closed: bool,
                 origins: dict | None, topics: dict | None, untag: dict,
                 unlink: set, linked: set, read: int, unlink_read: dict) -> dict:
    from .merge import recorded_then
    from .tiers import DetailReader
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
    cut = sorted(
        x for x in unlink if x[0] in ids and (x[1] in ids or not closed) and conn.execute(
            "SELECT 1 FROM memory WHERE id = ?", (x[1],)).fetchone() and not conn.execute(
            "SELECT 1 FROM memory_link WHERE memory_id = ? AND related_id = ? "
            "AND relation = ?", x).fetchone())
    refs |= {x[1] for x in cut}            # the other end, so both sides know it
    rows = sorted(ids | refs)

    # a plain connection: a delta is a transfer file, not a store of this
    # machine's, so it is never registered or announced
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    out = sqlite3.connect(str(dest))
    out.row_factory = sqlite3.Row
    out.execute("PRAGMA synchronous = OFF")     # used once and deleted: a power cut only
    _setup(out)                                 # means that it is built again
    try:
        out.execute("INSERT INTO meta(key, value) VALUES ('store_uuid', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (uid,))
        al = conn.execute("SELECT value FROM meta WHERE key = 'project_aliases'").fetchone()
        if al and not closed:
            out.execute("INSERT INTO meta(key, value) VALUES ('project_aliases', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (al[0],))
        if origins is not None:       # rows not named here did not come from there
            out.execute("INSERT INTO meta(key, value) VALUES ('delta_origins', '1')")
        cols = [c for c in _cols(conn, "memory") if c in set(_cols(out, "memory"))]
        at = {c: i for i, c in enumerate(cols)}
        archived = DetailReader(conn, conn.execute("PRAGMA database_list").fetchone()[2])
        ins = f"INSERT INTO memory ({', '.join(cols)}) VALUES ({_q(cols)})"
        sel = f"SELECT {', '.join(cols)} FROM memory WHERE id IN "
        # superseded_by may point at a row outside the delta: insert without
        # foreign-key enforcement (merge remaps it, or leaves it unset)
        out.execute("PRAGMA foreign_keys = OFF")
        sessions = set()
        for chunk in _chunks(rows):
            for r in conn.execute(sel + f"({_q(chunk)})", chunk):
                vals = list(r)
                if vals[at["retention_tier"]] != "hot":
                    # the archive stays here, so its detail travels in the row
                    if vals[at["detail"]] is None:
                        vals[at["detail"]] = archived.get(vals[at["id"]])
                    vals[at["retention_tier"]] = "hot"
                out.execute(ins, vals)
            sessions |= {r[0] for r in conn.execute(
                f"SELECT DISTINCT session_id FROM memory WHERE id IN ({_q(chunk)}) "
                f"AND session_id IS NOT NULL", chunk)}
        n_links = 0
        for chunk in _chunks(sorted(ids)):
            q = _q(chunk)
            for r in (conn.execute(f"SELECT tp.name, mt.memory_id FROM memory_topic mt "
                                   f"JOIN topic tp ON tp.id = mt.topic_id "
                                   f"WHERE mt.memory_id IN ({q})", chunk)
                      if topics is None else
                      [(t, i) for i in chunk for t in topics.get(i, ())]):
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
            for r in () if topics is not None else conn.execute(
                    f"SELECT memory_id, query, model, vector, created, "
                    f"retracted FROM recall_feedback WHERE memory_id IN ({q})", chunk):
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
        gone = [(m, t) for m, names in untag.items() if m in ids for t in names
                if not conn.execute("SELECT 1 FROM memory_topic mt JOIN topic tp ON "
                                    "tp.id = mt.topic_id WHERE mt.memory_id = ? AND "
                                    "tp.name = ?", (m, t)).fetchone()]
        if gone:
            out.execute("CREATE TABLE sync_untag (memory_id INTEGER, topic TEXT)")
            out.executemany("INSERT INTO sync_untag VALUES (?, ?)", gone)
        if cut:
            out.execute("CREATE TABLE sync_unlink (memory_id INTEGER, related_id INTEGER, "
                        "relation TEXT, read INTEGER)")
            out.executemany("INSERT INTO sync_unlink VALUES (?, ?, ?, ?)",
                            [(*x, unlink_read.get(tuple(x))) for x in cut])
        if linked:
            out.execute("CREATE TABLE sync_linked (memory_id INTEGER, related_id INTEGER, "
                        "relation TEXT)")
            out.executemany("INSERT INTO sync_linked VALUES (?, ?, ?)", sorted(linked))
            out.execute("INSERT INTO meta(key, value) VALUES ('delta_read', ?)",
                        (str(int(read)),))
        for mid, (store, row) in (origins or {}).items():
            if mid in ids:
                out.execute("INSERT OR IGNORE INTO merge_origin(source_store, source_row, "
                            "memory_id) VALUES (?, ?, ?)", (store, row, mid))
                then = recorded_then(conn, store, row)
                if then:
                    out.execute("INSERT OR IGNORE INTO merge_same VALUES (?, ?, ?)",
                                (store, row, then))
        out.commit()
        out.execute("PRAGMA journal_mode = DELETE")      # one self-contained file
    finally:
        out.close()
    for side in ("-wal", "-shm"):
        Path(str(dest) + side).unlink(missing_ok=True)
    return {"memories": len(ids), "referenced": len(refs - ids), "links": n_links}


def _untagged(rows) -> dict:
    """{memory id: [topic]} from journal rows (memory_id, what)."""
    out: dict = {}
    for mid, what in rows:
        if what.startswith("untag:"):
            out.setdefault(mid, []).append(what[6:])
    return out


def _unlinked(rows) -> set:
    """{(memory id, related id, relation)} from journal rows (memory_id, what)."""
    return _link_rows(rows, "unlink:")


def _link_rows(rows, kind: str) -> set:
    out = set()
    for mid, what in rows:
        if what.startswith(kind):
            _, related, relation = what.split(":", 2)
            out.add((mid, int(related), relation))
    return out


def new_links(conn: sqlite3.Connection) -> set:
    """Links this store's journal says were made here (on a computer: since its
    last sync)."""
    return _made_links(conn, conn.execute("SELECT memory_id, what FROM sync_journal "
                                          "WHERE what LIKE 'link%'").fetchall())


def _made_links(conn: sqlite3.Connection, rows) -> set:
    """The links journal rows say were made. A row from an older version names only the
    memory, so every link from it counts: better one back than one lost."""
    out = _link_rows(rows, "link:")
    for mid in {r[0] for r in rows if r[1] == "link"}:
        out |= {tuple(r) for r in conn.execute(
            "SELECT memory_id, related_id, relation FROM memory_link WHERE memory_id = ?",
            (mid,))}
    return out


def removed_links(conn: sqlite3.Connection) -> dict:
    """{link: journal entry} of those this store's journal says were taken back. One that is here all the
    same was made again. A pruned memory's number can be given out again, so a
    removal from before either memory came here is about another one."""
    gone = {}
    for seq, mid, what in conn.execute("SELECT seq, memory_id, what FROM sync_journal "
                                       "WHERE what LIKE 'unlink:%' ORDER BY seq"):
        for x in _link_rows([(mid, what)], "unlink:"):
            gone[x] = seq
    if not gone:
        return {}
    came = dict(conn.execute("SELECT memory_id, MAX(seq) FROM sync_journal "
                             "WHERE what = 'memory' GROUP BY memory_id").fetchall())
    return {x: seq for x, seq in gone.items()
            if seq > came.get(x[0], 0) and seq > came.get(x[1], 0)}


def server_page(conn: sqlite3.Connection, since: int, dest: Path,
                limit: int = PULL_PAGE, client: str | None = None) -> dict:
    """One page of what changed on this (server) store after journal entry
    `since`, written to `dest`, naming the rows that came from the store
    `client`. Returns {next, more, memories}."""
    rows = conn.execute("SELECT seq, memory_id, what FROM sync_journal WHERE seq > ? "
                        "ORDER BY seq LIMIT ?", (int(since), int(limit))).fetchall()
    nxt = rows[-1][0] if rows else int(since)
    more = conn.execute("SELECT 1 FROM sync_journal WHERE seq > ? LIMIT 1",
                        (nxt,)).fetchone() is not None
    own = None if not client else {r[1]: (client, r[0]) for r in conn.execute(
        "SELECT source_row, memory_id FROM merge_origin WHERE source_store = ? "
        "ORDER BY source_row", (client,))}
    counts = build_delta(conn, {r[1] for r in rows}, dest, origins=own,
                         untag=_untagged(r[1:] for r in rows),
                         unlink=_unlinked(r[1:] for r in rows))
    return {"next": nxt, "more": more, "memories": counts["memories"]}


# What an inbox topic looks like (auto_topic makes these), and a writer's name:
# both are shown to every client of the server, so neither is free text.
_TOPIC_SHAPE = re.compile(r"[^\W_][\w.-]{0,63}")
_WRITER_MAX = 60


def clean_inbox(raw, *, strict: bool = False) -> dict | None:
    """An inbox setting in its one canonical form, or None when it names no
    topic. Raises ValueError on anything that isn't {topics: [str], from: [str]},
    plus `direct: true` for one that takes only notes written on the server.
    `strict` (a new setting, and the server) also checks the topics' shape."""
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
    if strict:
        for t in out["topics"]:
            if not _TOPIC_SHAPE.fullmatch(t):
                raise ValueError(f"inbox topic {t[:70]!r}: use letters, digits and "
                                 "hyphens, no spaces, at most 64 characters")
        if any(len(w) > _WRITER_MAX or not w.isprintable() for w in out["from"]):
            raise ValueError(f"inbox from: a writer's name is one line of at most "
                             f"{_WRITER_MAX} characters")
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
    slug = re.sub(r"[\W_]+", "-", (name or "").lower()).strip("-")
    return f"for-{slug}" if slug else None


def _addressed(conn: sqlite3.Connection, inbox: dict | None) -> set:
    """Live memories in a page that carry an inbox topic, from a writer it
    accepts. This is the computer's own check that a note is for IT. Who wrote
    the note is the server's verdict (origin.py): writer and source are labels
    the sender chose."""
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
                f"AND m.superseded_time IS NULL "
                f"AND mt.topic_id IN ({_q(chunk)})", chunk):
            if inbox.get("direct") and source != DIRECT_SOURCE:
                continue
            if not inbox["from"] or (writer or "").strip().lower() in inbox["from"]:
                out.add(mid)
    return out


class _Chains:
    """Supersede chains of this (server) store as ONE computer may see them:
    only its own memories, those it already holds, and what may reach its inbox.
    A chain is followed to its real end, and what it may not see is skipped."""

    def __init__(self, conn, own, held, origins):
        self.own, self.held, self.origins = set(own), set(held), origins
        self.next, self.prev = {}, {}
        self.retired = {}
        for mid, by, when in conn.execute(
                "SELECT id, superseded_by, superseded_time FROM memory "
                "WHERE superseded_by IS NOT NULL OR superseded_time IS NOT NULL"):
            self.retired[mid] = when
            if by is not None:
                self.next[mid] = by
                self.prev.setdefault(by, []).append(mid)

    def why(self, mid: int) -> str | None:
        """Why this computer may have the memory's text, or None."""
        if mid in self.own:
            return "own"
        if mid in self.held:
            return "held"
        return "sender" if self.origins.topics(mid) is not None else None

    def walk(self, mid: int) -> tuple[list, str]:
        """(the visible memories after `mid`, how the chain ends): 'end' at the
        last of them, 'forgotten' further on, or 'newer' further on."""
        path, seen, last = [], {mid}, mid
        while (n := self.next.get(last)) is not None and n not in seen:
            seen.add(n)
            last = n
            if self.why(n):
                path.append(n)
        if last == (path[-1] if path else mid):
            return path, "end"
        return path, "forgotten" if last in self.retired else "newer"

    def current(self, mid: int) -> bool:
        """Is `mid` the newest version this computer may see, and not forgotten?"""
        path, end = self.walk(mid)
        return not path and (end == "newer" or (end == "end" and mid not in self.retired))

    def before(self, mid: int) -> set:
        """Every memory `mid` replaced, directly or through others."""
        out, todo = set(), [mid]
        while todo:
            for p in self.prev.get(todo.pop(), ()):
                if p not in out:
                    out.add(p)
                    todo.append(p)
        return out - {mid}


# What a corrections page says about itself, beside the memories: why each row
# may come here, and which of them have a newer version that may not.
_VERDICTS = ("CREATE TABLE sync_verdict (memory_id INTEGER PRIMARY KEY, why TEXT NOT NULL)",
             "CREATE TABLE sync_newer (memory_id INTEGER PRIMARY KEY)")


def corrections_page(conn: sqlite3.Connection, since: int, client: str, held,
                     dest: Path, limit: int = PULL_PAGE, inbox: dict | None = None, *,
                     client_id: str | None = None, blocked=()) -> dict:
    """One page of corrections, for a push-only machine whose store is `client`:
    memories it sent (or lists in `held`, by this store's ids) that were
    superseded, forgotten or whose reminder was delivered after journal entry `since`,
    and links between two such memories that were taken back.
    With `inbox`, notes saved for that machine come too.

    A replacement comes along only when this machine wrote it or holds it, or
    when it could have come as a note (see origin.py). Others are skipped: the
    chain is joined up around them, and when nothing newer may come the machine
    keeps its version, marked as having a newer one here. A forget at the end of
    the chain always comes, and no text with it.
    Returns {next, more, memories}."""
    from .origin import Origins
    top = journal_max(conn)
    own = {r[1]: (client, r[0]) for r in conn.execute(
        "SELECT source_row, memory_id FROM merge_origin WHERE source_store = ? "
        "ORDER BY source_row", (client,))}
    origins = Origins(conn, client_id, blocked)
    chains = _Chains(conn, own, (int(h) for h in held), origins)
    theirs = chains.own | chains.held
    mail = {m for m in origins.addressed(inbox) - set(own) if chains.current(m)}
    hits = []
    for seq, mid, what in conn.execute(
            "SELECT seq, memory_id, what FROM sync_journal WHERE seq > ? AND seq <= ? "
            "AND (what IN ('supersede', 'reminder', 'origin') OR what LIKE 'unlink:%') "
            "ORDER BY seq",
            (int(since), top)).fetchall():
        if what == "origin":
            about = {mid} & mail
        elif what == "reminder":
            about = {mid} & theirs
        elif what != "supersede":
            cut = _unlinked([(mid, what)])
            about = {m for x in cut for m in x[:2]}
            if not about <= theirs:
                continue
            hits.append((seq, about, cut))
            continue
        else:            # a replacement further on can be one that may not come
            about = ({mid} | chains.before(mid)) & theirs
        if about:
            hits.append((seq, about, set()))
    more = len(hits) > limit
    hits = hits[:limit]
    nxt = hits[-1][0] if more else max(top, int(since))
    point, newer = {}, set()               # id -> (superseded_by, superseded_time)
    for mid in set().union(*(h[1] for h in hits)) if hits else ():
        path, end = chains.walk(mid)
        row = [mid, *path]
        for a, b in zip(row, row[1:]):
            point[a] = (b, chains.retired.get(a))
        z = row[-1]
        if end != "newer":
            # itself retired with no successor, or everything after it was
            point[z] = (None, chains.retired.get(z))
        else:
            # neither field set: 1.16.0 reads a date with no successor as a forget
            point[z] = (None, None)
            newer.add(z)
    counts = build_delta(conn, set(point), dest, closed=True, origins=own,
                         topics={m: origins.topics(m) or () for m in point},
                         unlink=set().union(*(h[2] for h in hits)))
    d = sqlite3.connect(str(dest))
    try:
        with d:
            for stmt in _VERDICTS:
                d.execute(stmt)
            d.executemany("UPDATE memory SET superseded_by = ?, superseded_time = ? "
                          "WHERE id = ?", [(b, t, m) for m, (b, t) in point.items()])
            d.executemany("INSERT INTO sync_verdict VALUES (?, ?)",
                          [(m, chains.why(m)) for m in point])
            d.executemany("INSERT INTO sync_newer VALUES (?)", [(m,) for m in newer])
    finally:
        d.close()
    return {"next": nxt, "more": more, "memories": counts["memories"]}


def _with_successors(conn, ids: set, only: set) -> set:
    """`ids` plus the memories that supersede them, to the newest, as far as
    each step is in `only`."""
    out, todo = set(ids), set(ids)
    while todo:
        nxt = set()
        for chunk in _chunks(sorted(todo)):
            nxt |= {r[0] for r in conn.execute(
                f"SELECT superseded_by FROM memory WHERE id IN ({_q(chunk)}) "
                f"AND superseded_by IS NOT NULL", chunk)}
        todo = (nxt & only) - out
        out |= todo
    return out


def apply_corrections(conn: sqlite3.Connection, delta: Path, server: str, *,
                      label: str, inbox: dict | None = None) -> dict:
    """Merge a corrections page into this store. Trusts the page only for rows
    this store already holds, and for what the server says it recorded as a
    connected assistant's: a note matching this store's own `inbox`, or a
    replacement. Anything else in it is dropped, so push-only stays push-only
    whatever the server sends. A server that records no origins says nothing
    about who wrote a row, so from one only what is already here is updated."""
    from .merge import merge_stores, note_pair, same_rows, store_uuid
    here = {r[0] for r in conn.execute("SELECT id FROM memory")}
    d = sqlite3.connect(str(delta))
    try:
        verdict, newer = _verdicts(d)
        vouched = {m for m, why in verdict.items() if why == "sender"}
        mail = _addressed(d, inbox) & vouched
        # a row this store wrote is found by the id it had here, so an edit
        # made in place since can't turn it into a second copy
        known = same_rows(d, conn, {r[0]: r[1] for r in d.execute(
            "SELECT memory_id, source_row FROM merge_origin WHERE source_store = ?",
            (store_uuid(conn),)) if r[1] in here}, t_id=store_uuid(conn))
        sids = {r[0] for r in d.execute("SELECT id FROM memory")}
        known.update(same_rows(d, conn, {r[0]: r[1] for r in conn.execute(
            "SELECT source_row, memory_id FROM merge_origin WHERE source_store = ?",
            (server,)) if r[0] in sids}, src_id=server))
        recorded = dict(d.execute("SELECT id, recorded_time FROM memory"))
        may = set(known) | vouched
        keep = _with_successors(d, set(known) | mail, only=may) & may
        delivered = len(mail - set(known))
        fresh = sorted(keep - set(known))       # new here: notes and their editions
        gists = {}
        for chunk in _chunks(fresh):
            gists.update(d.execute(f"SELECT id, gist FROM memory WHERE id IN "
                                   f"({_q(chunk)})", chunk).fetchall())
        for chunk in _chunks(sorted(sids - keep)):
            d.execute(f"DELETE FROM memory WHERE id IN ({_q(chunk)})", chunk)
        d.commit()
    finally:
        d.close()
    if not keep:
        return {"corrected": 0, "inserted": 0, "delivered": 0, "arrived": []}
    with conn:
        for sid, mid in known.items():
            note_pair(conn, server, sid, mid, recorded[sid])

    def retired() -> int:
        return conn.execute("SELECT COUNT(*) FROM memory WHERE superseded_by IS NOT NULL "
                            "OR superseded_time IS NOT NULL").fetchone()[0]
    before = retired()
    m = merge_stores(delta, conn, label=label, sync=True, keep_journal=False,
                     target_name="this store")
    _mark_newer(conn, server, keep, newer & keep)
    # each store numbers its own rows: say which server number became which
    # number here, so a reader told "#812" can find it (field note 2026-12-14)
    arrived = []
    for sid in fresh:
        mid = from_server(conn, sid)
        if mid is not None:
            arrived.append({"server": sid, "local": mid, "gist": gists.get(sid) or ""})
    return {"corrected": max(0, retired() - before), "inserted": m.inserted,
            "delivered": delivered, "arrived": arrived}


def _verdicts(d: sqlite3.Connection) -> tuple[dict, set]:
    """({row: why it may come}, {rows with a newer version that may not}) of a
    corrections page; empty from a server that doesn't say."""
    if not d.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                     "AND name = 'sync_verdict'").fetchone():
        return {}, set()
    return (dict(d.execute("SELECT memory_id, why FROM sync_verdict").fetchall()),
            {r[0] for r in d.execute("SELECT memory_id FROM sync_newer")})


def _mark_newer(conn: sqlite3.Connection, server: str, rows: set, newer: set) -> None:
    """Remember which memories here have a newer version on the server that
    stays there, and drop the mark from those that no longer do."""
    local = {r[0]: r[1] for r in conn.execute(
        "SELECT source_row, memory_id FROM merge_origin WHERE source_store = ?",
        (server,)) if r[0] in rows}
    with conn:
        conn.execute("CREATE TABLE IF NOT EXISTS sync_newer (memory_id INTEGER PRIMARY KEY)")
        conn.executemany("DELETE FROM sync_newer WHERE memory_id = ?",
                         [(m,) for s, m in local.items() if s not in newer])
        conn.executemany("INSERT OR IGNORE INTO sync_newer VALUES (?)",
                         [(local[s],) for s in newer if s in local])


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
        fetch_all_again(conn)                # all that push mode left there
    return was != new


def fetch_all_again(conn: sqlite3.Connection) -> None:
    """Read the server's journal from its start at the next sync. What is here
    already is recognized; push mode moves the cursor past rows it leaves there."""
    _set_meta(conn, sync_down_seq=0)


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
        d["inbox"] = clean_inbox(inbox, strict=True) or False        # False: turned off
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
    """Nothing is written when every value is there already: most of a sync's
    notes repeat the last one's, and each commit waits for the disk."""
    if not conn.in_transaction and all(
            _meta(conn, k) == (None if v is None else str(v)) for k, v in kv.items()):
        return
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


def _clocks(theirs) -> str | None:
    """The warning when the server's clock is in another zone than this one's:
    stored times carry no zone, so they shift by the difference."""
    from . import clock
    mine = clock.offset_minutes()
    if not isinstance(theirs, int) or abs(theirs - mine) < 5:
        return None
    return (f"the server's clock is on {clock.offset_text(theirs)} and this computer's on "
            f"{clock.offset_text(mine)}: times and reminders set on one are off by the "
            "difference on the other. If the server is not in its owner's zone, start it "
            "with `serve --timezone` (such as America/Chicago)")


def _server_went_back(conn: sqlite3.Connection, journal, marked: str) -> bool:
    """Was the server's store put back from a backup since the last sync? Its
    journal then ends before the entry this store read last (`marked`), or has
    another entry under that number. A server that says nothing is not judged."""
    if not isinstance(journal, dict) or not isinstance(journal.get("top"), int):
        return False
    seq, _, mark = marked.partition(":")
    read = int(seq or _meta(conn, "sync_down_seq", "0") or 0)
    return read > journal["top"] or bool(
        mark and journal.get("mark") and journal["mark"] != mark)


def _start_over(conn: sqlite3.Connection) -> None:
    """Send every memory again and read the server's journal from the start. What
    the other side has is recognised, so only what it lost arrives. Links go as
    made here: the backup can know of a removal and not that it was made again."""
    with conn:
        conn.execute("INSERT INTO sync_journal(memory_id, what) "
                     "SELECT id, 'memory' FROM memory ORDER BY id")
        conn.execute("INSERT INTO sync_journal(memory_id, what) SELECT memory_id, "
                     "'link:' || related_id || ':' || relation FROM memory_link")
    _set_meta(conn, sync_down_seq=0, sync_down_mark=None, sync_sent_unlinks=None)


MARKS_KEPT = 32


def _marks(conn: sqlite3.Connection) -> list:
    """Places in the server's journal this store has read to, oldest first, each
    with the mark the server gave for it: `[[entry, mark], ...]`."""
    try:
        got = json.loads(_meta(conn, "sync_down_marks") or "[]")
        return [[int(a), str(b)] for a, b in got]
    except (ValueError, TypeError):
        return []


def _keep_mark(conn: sqlite3.Connection, seq: int, mark: str) -> None:
    """Remember one more place. Past MARKS_KEPT, every second one of the older
    half goes: recent places stay close together, old ones thin out."""
    marks = [m for m in _marks(conn) if m[0] < seq] + [[int(seq), mark]]
    if len(marks) > MARKS_KEPT:
        half = len(marks) // 2
        marks = marks[:half:2] + marks[half:]
    _set_meta(conn, sync_down_marks=json.dumps(marks))


def _read_before_restore(conn: sqlite3.Connection, cli, heard: int) -> int:
    """How far this store had read the journal the server has NOW, after the
    server went back to a backup: the last remembered place, at most `heard`,
    whose mark the server still gives. Entries after it were written after the
    backup or are not known to be the ones read here, so a removal among them
    is one this store has not heard of. 0 when no place can be confirmed. A
    request that fails ends the sync (SyncError): nothing has been changed yet,
    and the next one asks again."""
    marks = _marks(conn)
    for seq, mark in reversed(marks):
        if seq > heard:
            continue
        now = cli.get("/sync/info", {"since": seq}).get("journal")
        if (isinstance(now, dict) and isinstance(now.get("top"), int)
                and now["top"] >= seq and now.get("mark") == mark):
            _set_meta(conn, sync_down_marks=json.dumps(
                [m for m in marks if m[0] <= seq]))
            return seq
    _set_meta(conn, sync_down_marks=None)
    return 0


def _sent_unlinks(conn: sqlite3.Connection) -> dict:
    """Removals this store sent and has not yet read back: link -> the server's
    journal entry they ended at, None while that upload's answer is not in."""
    try:
        sent = json.loads(_meta(conn, "sync_sent_unlinks") or "{}")
        out = {}
        for x in sent.get("links", ()):
            top = x[3] if len(x) > 3 else sent.get("top")   # one for all, before
            out[(int(x[0]), int(x[1]), str(x[2]))] = None if top is None else int(top)
        return out
    except (ValueError, TypeError, IndexError, AttributeError):
        return {}


def _first_sent(conn: sqlite3.Connection, own: bool = False) -> dict:
    """For the same removals: link -> the server's last journal entry when this
    store first tried to send it (absent when the server did not say). With
    `own`: this store's own journal entry of the removal at that first try."""
    at = 5 if own else 4
    try:
        sent = json.loads(_meta(conn, "sync_sent_unlinks") or "{}")
        return {(int(x[0]), int(x[1]), str(x[2])): int(x[at])
                for x in sent.get("links", ()) if len(x) > at and x[at] is not None}
    except (ValueError, TypeError, IndexError, AttributeError):
        return {}


def _keep_sent_unlinks(conn: sqlite3.Connection, sent: dict,
                       first: dict | None = None, own: dict | None = None) -> None:
    first = _first_sent(conn) if first is None else first
    own = _first_sent(conn, own=True) if own is None else own
    _set_meta(conn, sync_sent_unlinks=json.dumps(
        {"links": sorted(([*k, v, first.get(k), own.get(k)] for k, v in sent.items()),
                         key=lambda x: x[:3])},
        default=str) if sent else None)


def _knows_own(conn: sqlite3.Connection, made: set, heard: int, now: int = 0) -> int:
    """How far this store has read the server's journal, for links it says were
    made. A fetch that failed leaves the cursor before the removals this store
    itself had just sent, and it does know of those: each up to the entry its
    own upload ended at. One whose answer never came counts up to `now`, the
    server's last entry as this sync began: the server may have taken it in."""
    sent = _sent_unlinks(conn)
    known = [now if sent[x] is None else sent[x] for x in made if x in sent]
    return max([heard, *known])


def run(conn: sqlite3.Connection, cfg: dict, *, work_dir: Path | None = None,
        progress=None) -> dict:
    """One sync: send this store's journaled changes, then fetch the server's
    (in push mode, only corrections to memories this store holds).
    Returns a report dict. Raises SyncError (nothing half-done: each step is
    one merge transaction and the cursors move only after it commits)."""
    from .merge import merge_stores, store_uuid
    if not has_journal(conn):
        raise SyncError("this store has no sync journal: run `fornixdb sync set` first")
    if _outdated(conn):
        enable_journal(conn)
    cli = _client(cfg)
    work = Path(work_dir or tempfile.gettempdir())
    marked = _meta(conn, "sync_down_mark") or ""        # "ENTRY:what it was"
    info = cli.get("/sync/info", {"since": int(marked.partition(":")[0] or 0)})
    server = str(info.get("store_uuid") or "")
    mine = store_uuid(conn)
    if not server:
        raise SyncError("the server did not say which store it is")
    if server == mine:
        raise SyncError("the server's store has the same identity as this one (one is "
                        "a copy of the other); sync needs two different stores")
    if _meta(conn, "sync_server_uuid") not in (None, server):
        _set_meta(conn, sync_down_seq=0, sync_down_mark=None,     # another server store
                  sync_sent_unlinks=None, sync_down_marks=None, sync_restored_read=None)
        marked = ""
    _set_meta(conn, sync_server_uuid=server)
    went_back = _server_went_back(conn, info.get("journal"), marked)
    heard = int(_meta(conn, "sync_down_seq", "0") or 0)    # before anything starts it over
    if went_back:
        heard = _read_before_restore(conn, cli, heard)   # in the journal it has now
        _start_over(conn)
        _set_meta(conn, sync_restored_read=heard)   # a sync that fails now starts at 0
    elif _meta(conn, "sync_restored_read") is not None:    # that upload never finished
        heard = max(heard, int(_meta(conn, "sync_restored_read") or 0))
    features = info.get("features") or ()
    # The first time this store and a server that both carry forgets meet: send
    # everything forgotten here, and ask for the server's from the start. An
    # older version on either side let them pass.
    if "forgets" in features and _meta(conn, "sync_forgets") != server:
        with conn:
            _journal_forgotten(conn)
        _set_meta(conn, sync_down_seq=0, sync_forgets=server)
    # Removed links too: an older version of this store passed over them.
    unlinks = "unlinks" in features
    if unlinks and _meta(conn, "sync_unlinks") != server:
        _set_meta(conn, sync_down_seq=0, sync_unlinks=server)
        heard = 0
    push_only = mode(cfg) == "push"
    # Likewise for a server that knows where its memories came from: until then
    # this store took no notes and no replacements, so ask for them again.
    if "origins" in features:
        if _meta(conn, "sync_origins") != server:
            _set_meta(conn, sync_down_seq=0, sync_origins=server)
    else:
        _set_meta(conn, sync_origins=None)
    rep = {"server": cli.base, "mode": mode(cfg), "sent": 0, "fetched": 0,
           "inserted": 0, "corrected": 0, "delivered": 0, "pages": 0, "arrived": [],
           "clocks": _clocks(info.get("utc_offset")), "server_restored": went_back,
           "held_unlinks": 0}
    _set_meta(conn, sync_clocks=rep["clocks"])

    # ---- up: everything journaled so far
    top = journal_max(conn)
    changed = conn.execute("SELECT DISTINCT memory_id, what FROM sync_journal "
                           "WHERE seq <= ?", (top,)).fetchall()
    # an older server would pass over a removed link: keep those until it is upgraded
    held = "" if unlinks else " AND what NOT LIKE 'unlink:%'"
    if held:
        rep["held_unlinks"] = len(_unlinked(changed))
        changed = [r for r in changed if not r[1].startswith("unlink:")]
    ids = {r[0] for r in changed}
    if ids:
        fd, name = tempfile.mkstemp(prefix="fornixdb-sync-", suffix=".db", dir=work)
        os.close(fd)
        delta = Path(name)
        delta.unlink()
        try:
            # name the rows that came from this server: a memory retired here
            # must find ITS row there, not one that merely reads the same
            came = {m: (server, sid) for sid, m in conn.execute(
                "SELECT source_row, memory_id FROM merge_origin WHERE source_store = ? "
                "ORDER BY source_row", (server,))}
            cut, made = _unlinked(changed), _made_links(conn, changed)
            now = (info.get("journal") or {}).get("top")
            read = _knows_own(conn, made, heard, now if isinstance(now, int) else 0)
            # before the upload: its answer may be lost. A removal whose earlier
            # upload was answered is a new one: the link was made again since.
            # So is one journaled here after the first try: this store made the
            # link again itself in between, and took it back once more.
            sent, first = _sent_unlinks(conn), _first_sent(conn)
            own = _first_sent(conn, own=True)
            last = {}                        # link -> its newest removal in the journal
            for seq, mid, what in conn.execute(
                    "SELECT seq, memory_id, what FROM sync_journal WHERE seq <= ? "
                    "AND what LIKE 'unlink:%' ORDER BY seq", (top,)):
                for x in _unlinked([(mid, what)]):
                    last[x] = seq
            fresh = {x for x in cut if sent.get(x, 0) is not None
                     or last.get(x, 0) > own.get(x, top)}
            if fresh:
                sent.update({x: None for x in fresh})
                for x in fresh:
                    first.pop(x, None)
                    own[x] = last.get(x, top)
                    if isinstance(now, int):
                        first[x] = max(now, heard)
                _keep_sent_unlinks(conn, sent, first, own)
            c = build_delta(conn, ids, delta, origins=came, untag=_untagged(changed),
                            unlink=cut, linked=made, read=read,
                            unlink_read={x: first[x] for x in cut if x in first})
            after = _upload(cli, delta, progress).get("journal")
            with conn:
                conn.execute("DELETE FROM sync_journal WHERE seq <= ?" + held, (top,))
            _set_meta(conn, sync_restored_read=None)
            if isinstance(after, dict) and after.get("top"):    # in case the fetch fails
                _set_meta(conn, sync_down_mark=f"{int(after['top'])}:{after.get('mark') or ''}")
                if any(v is None for v in sent.values()):   # each keeps its own upload's
                    _keep_sent_unlinks(conn, {k: int(after["top"]) if v is None else v
                                              for k, v in sent.items()})
            rep["sent"] = c["memories"]
        finally:
            delta.unlink(missing_ok=True)

    # ---- down: page by page from our cursor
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
    rep["old_origins"] = push_only and "origins" not in features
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
                    rep["arrived"] += c.get("arrived", [])
                    rep["inserted"] += c["inserted"]
                else:
                    m = merge_stores(name, conn, label=label, sync=True,
                                     keep_journal=False, target_name="this store",
                                     loose=True)
                    rep["fetched"] += m.memories
                    rep["inserted"] += m.inserted
            finally:
                Path(name).unlink(missing_ok=True)
        rep["pages"] += 1
        since = nxt
        mark = headers.get("X-Sync-Mark")
        _set_meta(conn, sync_down_seq=since,
                  sync_down_mark=f"{since}:{mark}" if mark else None)
        if not more:
            if mark:
                _keep_mark(conn, since, mark)
            break
    _set_meta(conn, sync_last=time.strftime("%Y-%m-%dT%H:%M:%S"), sync_last_error=None,
              sync_sent_unlinks=None)       # the cursor is past them now
    if "tasks" in features:                 # task changes made while offline
        from .tasks import background
        background(conn, cfg)
    if "registry" in features:              # the registry both ways, and this computer's state
        from .registry_sync import background as registry_background
        registry_background(conn, cfg)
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


def from_server(conn: sqlite3.Connection, server_id) -> int | None:
    """The id here of the server's memory #server_id, if it reached this store
    by sync (an inbox note, a replacement, or a two-way fetch); else None.
    Each store numbers its own memories, so the same note has two numbers."""
    try:
        sid = int(server_id)
        server = _meta(conn, "sync_server_uuid")
    except (TypeError, ValueError, sqlite3.Error):
        return None
    if not server:
        return None
    r = conn.execute("SELECT memory_id FROM merge_origin WHERE source_store = ? "
                     "AND source_row = ?", (server, sid)).fetchone()
    return r[0] if r else None


def to_server(conn: sqlite3.Connection, local_id) -> int | None:
    """The server's id for memory #local_id here, when it came from the server."""
    try:
        server = _meta(conn, "sync_server_uuid")
        if not server:
            return None
        r = conn.execute("SELECT source_row FROM merge_origin WHERE source_store = ? "
                         "AND memory_id = ?", (server, int(local_id))).fetchone()
    except (TypeError, ValueError, sqlite3.Error):
        return None
    return r[0] if r else None


def resolve_server_ref(conn: sqlite3.Connection, ref: str) -> tuple[str, str | None]:
    """For `show`/`lineage`: (ref to look up here, a note for the reader or None).
    'server:812' (or 's812') means the server's #812; a plain number that
    is not in this store but arrived from the server under another number is
    found by that too."""
    raw = str(ref).strip()
    low = raw.lower()
    explicit = None
    if low.startswith("server:"):
        explicit = raw.split(":", 1)[1].strip()
    elif len(raw) > 1 and low[0] == "s" and raw[1:].isdigit():
        explicit = raw[1:]
    if explicit is not None:
        mid = from_server(conn, explicit)
        if mid is None:
            return raw, None            # the miss note explains
        return str(mid), f"server #{explicit} is #{mid} in this store"
    if raw.isdigit():
        here = conn.execute("SELECT 1 FROM memory WHERE id = ?", (int(raw),)).fetchone()
        mid = from_server(conn, raw)
        if not here and mid is not None:
            return str(mid), (f"#{raw} is not a number in this store; the server's "
                              f"#{raw} arrived here as #{mid}")
        if here and mid is not None and mid != int(raw):
            return raw, (f"showing this store's #{raw}; the server's #{raw} is "
                         f"#{mid} here (`show server:{raw}`)")
    return raw, None


HOSTED_LOOKUP_TIMEOUT = 5.0


def _cfg_of(conn: sqlite3.Connection) -> tuple[str | None, dict | None]:
    try:
        dbfile = next((f for _, n, f in conn.execute("PRAGMA database_list")
                       if n == "main" and f), None)
        return dbfile, (load(dbfile) if dbfile else None)
    except Exception:
        return None, None


def _server_form(ref: str) -> str:
    """'server:812' / 's812' name the server's #812, which the server calls 812."""
    raw = str(ref).strip()
    if raw.lower().startswith("server:"):
        return raw.split(":", 1)[1].strip()
    if len(raw) > 1 and raw[0] in "sS" and raw[1:].isdigit():
        return raw[1:]
    return raw


def hosted_read(conn: sqlite3.Connection, verb: str, ref: str, extra=(), *,
                timeout: float = HOSTED_LOOKUP_TIMEOUT) -> dict | None:
    """Run a read (`show`/`lineage`) for `ref` on the server this store syncs
    with, for a miss here. None when the store doesn't sync; else
    {"url", "rc", "stdout", "stderr"} or {"url", "error"}. Sends only the
    command line (the ref), to the owner's own server."""
    _, cfg = _cfg_of(conn)
    if not cfg:
        return None
    from . import remote as rm
    url = base_url(cfg["url"])
    try:
        rc = rm.RemoteClient(cfg["url"], cfg["token"], ca_file=cfg.get("ca_file"),
                             insecure_lan=bool(cfg.get("insecure_lan")))
        out = rc.hook("/cli", {"argv": [verb, _server_form(ref), *extra],
                               "cwd": os.getcwd()}, timeout=timeout)
    except Exception as e:                     # offline, slow, refused: just say so
        return {"url": url, "error": str(e) or type(e).__name__}
    return {"url": url, "rc": int(out.get("rc") or 0),
            "stdout": out.get("stdout", ""), "stderr": out.get("stderr", "")}


def addressed_here(conn: sqlite3.Connection, shown: str) -> str | None:
    """The inbox topic of this computer that a `show` printout carries, if any:
    the note will arrive here at the next sync."""
    _, cfg = _cfg_of(conn)
    box = current_inbox(conn, cfg) if cfg else None
    if not box:
        return None
    for line in shown.splitlines():
        if line.startswith("topics:"):
            have = {t.strip() for t in line.split(":", 1)[1].split(",")}
            hit = [t for t in box["topics"] if t in have]
            return hit[0] if hit else None
    return None


def miss_hint(conn: sqlite3.Connection, ref: str) -> str | None:
    """Why `show <ref>` found nothing and where to look, for a store that syncs.
    None for a store that does not."""
    try:
        dbfile = next((f for _, n, f in conn.execute("PRAGMA database_list")
                       if n == "main" and f), None)
        cfg = load(dbfile) if dbfile else None
    except Exception:
        return None
    if not cfg:
        return None
    raw = str(ref).strip()
    num = raw.split(":", 1)[1] if raw.lower().startswith("server:") else (
        raw[1:] if raw[:1].lower() == "s" and raw[1:].isdigit() else raw)
    if not num.isdigit():
        return ("not in this store. It may be on the server: "
                f"`fornixdb show --hosted {raw}` or `fornixdb recall --hosted \"...\"`.")
    return (f"not in this store. Each store numbers its memories separately, so "
            f"#{num} may be the server's number: `fornixdb show --hosted {num}` reads "
            f"it there. A note for this machine arrives under a new number at the "
            f"next sync (`fornixdb sync` fetches it now).")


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
            "old_origins": bool(cfg) and mode(cfg) == "push"
            and _meta(conn, "sync_server_uuid") is not None
            and _meta(conn, "sync_origins") is None,
            "clocks": _meta(conn, "sync_clocks") if cfg else None,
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


def _apart(windows: bool) -> dict:
    """How a background run is kept apart from its caller. On Windows never with
    DETACHED_PROCESS: Windows then ignores CREATE_NO_WINDOW, and a venv's
    python.exe, left with no console to share, opens one on the screen for the
    real Python it starts."""
    if not windows:
        return {"start_new_session": True}
    return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x8000000)}


def spawn_background(db_path, conn: sqlite3.Connection | None = None) -> bool:
    """Start `fornixdb sync --quiet` detached, so a hook never waits on the
    network. Returns False when this store does not sync, or when
    FORNIXDB_BACKGROUND_SYNC=off (the test suite sets it: a detached sync
    would hold a throwaway store open, and Windows cannot delete an open file)."""
    if os.environ.get("FORNIXDB_BACKGROUND_SYNC", "").strip().lower() in ("off", "0", "no", "false"):
        return False
    if not load(db_path):
        return False
    if conn is not None:
        _set_meta(conn, sync_last_try=time.time())
    cmd = [sys.executable, "-m", "fornixdb", "--db", str(db_path), "sync", "--quiet"]
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
          "stderr": subprocess.DEVNULL, "close_fds": True}
    kw.update(_apart(os.name == "nt"))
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
