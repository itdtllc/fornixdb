"""Where a memory on a server came from, as the SERVER saw it arrive.

`memory.source` and `memory.writer` are labels: whoever writes a row chooses
them, and an uploaded row keeps the ones it came with. They are fine for
display and no basis for deciding what reaches another computer's inbox. This
record is: only the server writes it, in the same transaction as the memory,
and it is never uploaded, never sent down and not settable by any command.
(`merge` and the sync delta name the tables they copy; this is not one.)

Kept by a server only (`Hub` creates the table); a store that serves nobody
never has it. A memory without a record is never delivered: that covers every
row another computer synced up, and everything saved before the record existed.

`hold` is the decision made when the note was saved, so the reply the writer
got stays true:
  NULL            deliverable
  'token'         written with a computer's own token, not a connector login or
                  a token the owner made for an assistant
  'claimed'       a computer reported that one of its sessions made this save
                  (that computer itself may still receive it)
  'unintroduced'  the owner introduced senders, and this save carried no pass
  'conflict'      it carried a pass AND a computer claimed it
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import sqlite3
import time
import unicodedata

SCHEMA = """CREATE TABLE IF NOT EXISTS memory_origin (
    memory_id       INTEGER PRIMARY KEY,
    via             TEXT NOT NULL,      -- connector | assistant | token
    client_id       TEXT NOT NULL,
    client          TEXT,
    app             TEXT,               -- what the app called itself: a claim
    conn            TEXT,               -- short hash of the MCP session id
    sender_id       TEXT,
    sender          TEXT,
    claimed_id      TEXT,               -- client id of the computer that reported it
    claimed_by      TEXT,
    claimed_session TEXT,
    topics          TEXT NOT NULL,      -- JSON: the topics it was SAVED with
    text_hash       TEXT NOT NULL,
    hold            TEXT,
    at              REAL NOT NULL
)"""

# A computer may send memories that others wrote (it fetched them, or merged
# another store), so an uploaded row's writer can't be corrected: recall says
# which computer sent it instead. `writer` is here so that the mark ends if a
# pruned memory's id goes to a new one.
SENT_BY = """CREATE TABLE IF NOT EXISTS memory_sent_by (
    memory_id INTEGER PRIMARY KEY,
    sent_by   TEXT NOT NULL,
    writer    TEXT NOT NULL
)"""

# The ways in that can reach an inbox: a connector login, and a token the owner
# made for an assistant. A computer's own token never can.
DELIVERS = ("connector", "assistant")

# The evidence about the request being served: {app, conn, sender_id, sender,
# claimed_id, claimed_by, claimed_session, hold}. One MCP object serves every
# connection of a client, so this can't live on it.
CALL: contextvars.ContextVar = contextvars.ContextVar("origin_call", default=None)

# The saves a computer reports and a pass can vouch for.
SAVE_TOOLS = ("remember", "remember_many", "remind_me")


def ensure(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute(SCHEMA)
        conn.execute(SENT_BY)


def has_origins(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                        "AND name = 'memory_origin'").fetchone() is not None


def text_hash(gist: str | None, detail: str | None) -> str:
    return hashlib.sha256(f"{gist or ''}\x1f{detail or ''}".encode()).hexdigest()


def record(conn: sqlite3.Connection, memory_id: int, *, via: str, client_id: str,
           client: str | None, topics, call: dict | None = None) -> None:
    """Write the record and its journal entry. Runs inside the caller's
    transaction, so a memory is never there without it."""
    c = call or {}
    g, d = conn.execute("SELECT gist, detail FROM memory WHERE id = ?",
                        (memory_id,)).fetchone()
    clean = sorted({str(t).strip().lower() for t in topics or () if str(t).strip()})
    # REPLACE: a pruned memory's id can be given to a new one
    conn.execute(
        "INSERT OR REPLACE INTO memory_origin(memory_id, via, client_id, client, app, conn, "
        "sender_id, sender, claimed_id, claimed_by, claimed_session, topics, text_hash, "
        "hold, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (memory_id, via, client_id, client, c.get("app"), c.get("conn"),
         c.get("sender_id"), c.get("sender"), c.get("claimed_id"), c.get("claimed_by"),
         c.get("claimed_session"), json.dumps(clean), text_hash(g, d),
         c.get("hold") if via in DELIVERS else "token", time.time()))
    conn.execute("INSERT INTO sync_journal(memory_id, what) VALUES (?, 'origin')",
                 (memory_id,))


class Origins:
    """Answers, for one requesting computer, which memories may reach it."""

    def __init__(self, conn: sqlite3.Connection, client_id: str | None = None,
                 blocked=()):
        self.conn = conn
        self.client_id = client_id
        self.blocked = set(blocked)         # senders the owner ended
        self.on = has_origins(conn)
        self._seen: dict = {}

    def topics(self, memory_id: int) -> list[str] | None:
        """The topics the memory was saved with, when it may reach this
        computer; None when it may not."""
        if memory_id not in self._seen:
            self._seen[memory_id] = self._judge(memory_id)
        return self._seen[memory_id]

    def _judge(self, memory_id: int) -> list[str] | None:
        if not self.on:
            return None
        r = self.conn.execute(
            "SELECT o.via, o.hold, o.sender_id, o.claimed_id, o.topics, o.text_hash, "
            "m.gist, m.detail, o.client_id FROM memory_origin o JOIN memory m ON m.id = o.memory_id "
            "WHERE o.memory_id = ?", (memory_id,)).fetchone()
        if r is None or r[0] not in DELIVERS or r[2] in self.blocked:
            return None
        if r[0] == "assistant" and r[8] in self.blocked:
            return None
        if r[1] and not (r[1] == "claimed" and self.client_id
                         and r[3] == self.client_id):
            return None
        if r[5] != text_hash(r[6], r[7]):     # changed since, by whatever route
            return None
        return json.loads(r[4])

    def addressed(self, inbox: dict | None) -> set:
        """Memories saved for `inbox` that may reach this computer, live or not."""
        if not inbox or not self.on:
            return set()
        want, out = set(inbox["topics"]), set()
        for mid, topics, writer in self.conn.execute(
                "SELECT o.memory_id, o.topics, m.writer FROM memory_origin o "
                "JOIN memory m ON m.id = o.memory_id WHERE o.via IN (?, ?) "
                "AND o.topics <> '[]'", DELIVERS).fetchall():
            if (want & set(json.loads(topics))
                    and (not inbox["from"] or (writer or "").strip().lower() in inbox["from"])
                    and self.topics(mid) is not None):
                out.add(mid)
        return out


# ------------------------------------------------------------- fingerprints

def _canon(v):
    if isinstance(v, str):
        return " ".join(unicodedata.normalize("NFC", v).split())
    if isinstance(v, dict):
        return {str(k): _canon(x) for k, x in v.items() if x is not None}
    if isinstance(v, (list, tuple)):
        return [_canon(x) for x in v]
    return v


def fingerprint(tool: str, args: dict | None) -> str:
    """What a computer reports instead of the text, and what the server works
    out again when the save arrives. Spacing, Unicode form, key order and empty
    arguments don't change it; a pass is left out, so no one who reports a
    save has to have understood it."""
    a = {k: v for k, v in (args or {}).items() if k != "pass"}
    blob = json.dumps([tool, _canon(a)], sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8", "surrogatepass")).hexdigest()
