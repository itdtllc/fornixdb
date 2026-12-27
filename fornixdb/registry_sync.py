"""The capability registry seen from every computer (loop 1 step B).

It works the way shared tasks do (tasks.py). A store that syncs keeps its
registry on the server; a store that does not keeps it locally, unchanged.

  * The SERVER holds the one copy of the members. Every change is applied
    there by the same functions capability.py uses locally, with the
    writer stamped by the server.
  * Each COMPUTER keeps a mirror, and the mirror is its registry tables
    themselves: after a fetch the member rows are replaced from the server's
    snapshot in one write, so lookups (keyword and meaning) work unchanged
    and offline. A change made here is applied to the mirror at once and
    queued in `reg_outbox`. Each change has its own id (sent twice does
    nothing) and its age (a change that waited never overrides a newer one).
  * Up and down: each computer is believed only about itself. The server
    stamps every state report with the computer its token belongs to; a
    report about another computer is kept as a conflict for the owner and
    changes nothing. Other computers' states are kept here in
    `reg_remote_state`, never in `reg_state` (this computer's live sessions).

Who may do what on the server: a computer's own token may change anything,
admit (asked on that computer's terminal; in loop 1 any of the computers'
tokens is accepted, the known gap) and report its own state. An assistant's
token or a connector login may read and propose, nothing more. The hosted
copy never holds an IP address.

Registry tables stay out of `merge` and the sync delta: this is their only
way between computers.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid

from . import capability as cap

FORMAT = 1                     # the snapshot's shape; a reader refuses a newer one
NEEDS = "1.22.0"               # the first FornixDB with a shared registry
FRESH = 60                     # seconds a fetched registry counts as current
LOOKUP_TIMEOUT = 3.0           # how long a map or lookup waits for the server
BACKOFF = 300                  # seconds a map or lookup leaves a silent server alone
HEARD_WITHIN = 2 * 3600        # a computer silent longer reads "not heard from since"
AGE_MAX = 10 * 365 * 86400     # no change waited longer than this
OPS_KEEP = 30 * 86400          # change ids remembered this long (sent twice does nothing)
CONFLICTS_SENT = 50
AGE_SLACK = 5                  # seconds: ages are measured, so closer than this is a tie

# the member tables the server's copy replaces, parents first
MIRRORED = ("reg_super", "reg_capability", "reg_provider", "reg_alias", "reg_offer",
            "reg_address", "reg_record", "reg_pending", "reg_use", "reg_goal")

OPS = ("add", "set", "address", "seen", "record", "admit", "admit_all", "retire",
       "rename", "capability", "state", "adopt", "settle", "decline",
       "use", "release", "hold", "lift", "remove_rule",
       "goal", "verdict", "owner_verdict")
# only a computer's own token: not an assistant's, not a connector login
COMPUTER_ONLY = frozenset({"admit", "admit_all", "retire", "rename", "address", "state",
                           "adopt", "settle", "capability", "decline", "hold", "lift",
                           "remove_rule", "owner_verdict"})

_SHARED_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS reg_remote_state (
        computer    TEXT NOT NULL,
        uid         TEXT NOT NULL,
        session_id  TEXT,
        reach       TEXT,
        started_at  REAL,
        last_active REAL,
        checked_at  REAL,
        ended_at    REAL,
        PRIMARY KEY (computer, uid)
    )""",
    # loop 2: who said "starting" or "not now" on another computer, as that
    # computer reported it (its own record is reg_run)
    """CREATE TABLE IF NOT EXISTS reg_remote_run (
        id       INTEGER PRIMARY KEY,
        computer TEXT NOT NULL,
        uid      TEXT NOT NULL,
        what     TEXT NOT NULL,
        by       TEXT,
        for_whom TEXT,
        why      TEXT,
        at       REAL NOT NULL,
        lifts    INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS reg_computer (
        computer    TEXT PRIMARY KEY,
        reported_at REAL NOT NULL,
        by          TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS reg_conflict (
        id       INTEGER PRIMARY KEY,
        kind     TEXT NOT NULL,
        name     TEXT,
        computer TEXT,
        claim    TEXT NOT NULL,
        by       TEXT,
        at       REAL NOT NULL,
        n        INTEGER NOT NULL DEFAULT 1
    )""",
)
_SERVER_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS reg_op (
        op_id  TEXT PRIMARY KEY,
        at     REAL NOT NULL,
        answer TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS reg_made (
        uid     TEXT PRIMARY KEY,
        made_at REAL NOT NULL
    )""",
    # computers whose own registry has moved up (the first one's stays admitted)
    """CREATE TABLE IF NOT EXISTS reg_moved (
        computer TEXT PRIMARY KEY,
        at       REAL NOT NULL
    )""",
    # the login that listed each member, by its id: names can repeat or change
    """CREATE TABLE IF NOT EXISTS reg_login (
        uid   TEXT PRIMARY KEY,
        login TEXT NOT NULL
    )""",
)
_CLIENT_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS reg_outbox (
        id     INTEGER PRIMARY KEY AUTOINCREMENT,
        op_id  TEXT NOT NULL UNIQUE,
        body   TEXT NOT NULL,
        at     REAL NOT NULL,
        error  TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS reg_mirror (
        one        INTEGER PRIMARY KEY CHECK (one = 1),
        url        TEXT,
        fetched_at REAL NOT NULL DEFAULT 0,
        tried      REAL NOT NULL DEFAULT 0,
        problem    TEXT,
        adopted    TEXT,
        noted      REAL
    )""",
)
# columns added after a table first shipped: (table, column, type)
_LATER_COLUMNS = (("reg_conflict", "n", "INTEGER NOT NULL DEFAULT 1"),
                  ("reg_mirror", "noted", "REAL"))


class Refused(ValueError):
    """The server read the change and said no: final, never sent again."""

    def __init__(self, msg: str, status: int = 409):
        super().__init__(msg)
        self.status = status


class Unreachable(RuntimeError):
    """The server can't take it now: keep the change and try again later."""


class Blocked(Unreachable):
    """The server answers, but takes no change from this computer for now."""


class WrongServer(Unreachable):
    """This store syncs to another server than the one the copy is from. Said
    to the store that asked, never written into the shared copy: the store
    that is right must not be slowed or misled by it."""


def _has(conn, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                        (table,)).fetchone() is not None


def is_server_copy(conn) -> bool:
    """This store is a server's own registry: one a server has answered from
    (only a server makes its op table). On the server's computer, that is the
    copy to read, not the computer's shared tier."""
    return cap.is_server_store(conn)


def _ensure(conn, *schemas) -> None:
    cap.ensure(conn)
    if conn.in_transaction:
        conn.commit()
    with conn:
        for schema in (_SHARED_SCHEMA, *schemas):
            for stmt in schema:
                conn.execute(stmt)
        for table, col, kind in _LATER_COLUMNS:
            if _has(conn, table) and col not in _cols(conn, table):
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e):   # another process won the race
                        raise


# ------------------------------------------------------------- who is asking

def computer_of(name: str | None, kind: str, assistant: bool) -> str | None:
    """The computer a login belongs to, or None when it is not a computer's
    own token. A computer's token carries the name the owner gave it, which
    is also where its inbox topic comes from (`for-NAME`); `this_computer`
    on that computer reads the same topic, so both sides agree."""
    if kind != "static" or assistant:
        return None
    from .sync import auto_topic
    t = auto_topic(name)
    return cap.computer_slug(t[4:]) if t else None


# candidates only: a dotted quad, or a run of hex digits, colons and dots
# with "::" or three colons; `ipaddress` decides which are addresses, so
# "std::abc" or "run a::b" is ordinary text
_IP_CANDIDATE = re.compile(r"(?<![\w.:])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])"
                           r"|(?<![\w.:])[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*(?![\w.:])")
_ADDRESS_FIELDS = ("start_how", "stop_how", "check_how", "describe_at", "endpoint")


def ip_in(text) -> str | None:
    """The first IP address in a text, or None."""
    import ipaddress
    for m in _IP_CANDIDATE.finditer(str(text or "")):
        t = m.group(0).strip(".")
        if ":" in t and (("::" not in t and t.count(":") < 3)
                         or not any(ch.isdigit() for ch in t)):
            continue                        # "a::b" parses, but reads as text
        try:
            ipaddress.ip_address(t.split("%")[0])
            return t
        except ValueError:
            continue
    return None


def _no_ip(fields: dict) -> None:
    for k in _ADDRESS_FIELDS:
        if k in fields and ip_in(fields[k]):
            raise Refused(f"the hosted registry holds no IP addresses: {k} has one. "
                          "Use a host name or a session name instead", 409)


def _no_ip_said(c: dict, *, quote: bool = False) -> None:
    """The same for what a writer says about a member: why it is needed or
    stopped, what was asked, how it went. Checked where it is written, so the
    writer learns at once, and again by the server. `quote`: name the words to
    take out, for the writer's own screen only."""
    def words(found):
        return f" ('{found}')" if quote else ""
    keys = {"use": ("why",), "hold": ("why",), "record": ("request", "note"),
            "goal": ("goal", "note", "check"), "verdict": ("note", "check"),
            "owner_verdict": ("note", "check")}
    for name, part in c.get("with") or ():
        if found := ip_in(part):
            raise Refused(f"the hosted registry holds no IP addresses: the part of {name} has "
                          f"one{words(found)}. Use a host name or a session name instead (a "
                          "version number passes as v1.2.3.4)", 409)
    for k in keys.get(c.get("op"), ()):
        if found := ip_in(c.get(k)):
            raise Refused(f"the hosted registry holds no IP addresses: the "
                          f"{'reason' if k == 'why' else k} has one{words(found)}. Use a host name or a "
                          "session name instead (a version number passes as v1.2.3.4)", 409)


# ------------------------------------------------------------- one change

def _member(conn, name) -> sqlite3.Row | None:
    pid = cap._pid(conn, cap.clean_name(name)) if name else None
    if pid is None:
        return None
    return conn.execute("SELECT * FROM reg_provider WHERE id = ?", (pid,)).fetchone()


def _home(row) -> str | None:
    """The computer a member lives on, from its location."""
    try:
        loc = json.loads(row["location"] or "[]")
    except (ValueError, TypeError):
        return None
    return cap.computer_slug(loc[0]["value"]) if loc and loc[0].get("kind") == "computer" \
        else None


def _conflict_row(conn, kind: str, name, computer, claim, by) -> None:
    """One row per (kind, name, computer): a claim made again updates when
    and what it said and counts it, so a repeated one never piles up.
    Does not commit: the caller's write holds it."""
    vals = (json.dumps(claim, default=str)[:4000], (by or "")[:100], time.time())
    cur = conn.execute("UPDATE reg_conflict SET claim = ?, by = ?, at = ?, n = n + 1 "
                       "WHERE kind = ? AND IFNULL(name, '') = IFNULL(?, '') "
                       "AND IFNULL(computer, '') = IFNULL(?, '')",
                       (*vals, kind, name, computer))
    if cur.rowcount == 0:
        conn.execute("INSERT INTO reg_conflict(kind, name, computer, claim, by, at, n) "
                     "VALUES (?, ?, ?, ?, ?, ?, 1)", (kind, name, computer, *vals))


def _conflict(conn, kind: str, name, computer, claim, by) -> None:
    with conn:
        _conflict_row(conn, kind, name, computer, claim, by)


def settle(conn, ids=None) -> int:
    """The owner has seen these conflicts: they go. Returns how many. Always
    by number, so one that arrived after the owner looked stays."""
    if not _has(conn, "reg_conflict"):
        return 0
    with conn:
        ids = [int(i) for i in ids or []]
        return conn.execute(f"DELETE FROM reg_conflict WHERE id IN "
                            f"({', '.join('?' * len(ids))})", ids).rowcount if ids else 0


def _goal_uid(c: dict) -> str | None:
    g = c.get("goal")
    return g if isinstance(g, str) and re.fullmatch(r"[0-9a-f]{32}", g) else None


def dispatch(conn, c: dict, by: str | None, *, hold: bool = False,
             here: str | None = None, made: float | None = None,
             stamp: str | None = None) -> dict:
    """Apply one change with capability.py's own functions. The same code runs
    on a computer's mirror and on the server; the checks of who may do what
    are the server's (server_change). `here`: the computer this runs on, None
    on the server. `made`: when a change that waited was made, for what a goal
    says of itself. `stamp`: the owner's name on a verdict."""
    from . import registry_goal as rg
    op = c.get("op")
    under = rg.takes(conn, _goal_uid(c), by=by, by_uid=c.get("by_uid"), here=here) \
        if op in ("record", "use") else None        # another's goal: kept, but no part of it
    name = c.get("name")
    f = dict(c.get("fields") or {})
    if op == "add":
        p = cap.add(conn, name, by=by, observed=bool(c.get("observed")), uid=c.get("uid"),
                    **f)
        addr = c.get("address")
        if addr and addr.get("method"):
            p = cap.set_address(conn, name, addr["method"], computer=addr.get("computer"),
                                endpoint=addr.get("endpoint"), by=by)
        return p
    if op == "set":
        # never the owner's: admission is the only owner act, and it asks
        return cap.set_fields(conn, name, by=by, observed=bool(c.get("observed")),
                              hold=hold, **f)
    if op == "address":
        return cap.set_address(conn, name, c.get("method") or "", computer=c.get("computer"),
                               endpoint=c.get("endpoint"), by=by)
    if op == "seen":
        return cap.seen(conn, name, by=by, method=c.get("method"))
    if op == "record":
        return cap.record(conn, name, c.get("outcome") or "", c.get("request") or "", by=by,
                          rule_cited=bool(c.get("rule_cited")), note=c.get("note"),
                          memory_id=c.get("memory_id"), goal=under, made=made)
    if op == "admit":
        return cap.confirm(conn, name, by=by or "owner", own=c.get("own") or (),
                           add=c.get("add") or (), shown=c.get("shown"))
    if op == "admit_all":
        return cap.confirm_all(conn, list(c.get("names") or []), by=by or "owner",
                               shown=c.get("shown"))
    if op == "decline":
        return cap.decline(conn, name, by=by or "owner")
    if op in ("goal", "verdict", "owner_verdict"):
        kw = {"by": by or "unknown", "by_uid": c.get("by_uid"), "here": here, "now": made,
              "hosted": bool(c.get("hosted"))}
        if op == "goal" and not c.get("result"):
            return rg.open_goal(conn, c.get("goal"), uid=c.get("uid"), **kw)
        kw.update(note=c.get("note"), check=c.get("check"))
        if op == "goal":
            return rg.closed_goal(conn, c.get("goal"), c["result"], c.get("with") or (),
                                  uid=c.get("uid"), **kw)
        return rg.verdict(conn, c.get("uid"), c.get("result"), owner=op == "owner_verdict",
                          stamp=stamp, **kw)
    if op == "remove_rule":
        return cap.remove_rule(conn, name, c.get("rules") or (),
                               needs_ok=bool(c.get("needs_ok")), by=by or "owner")
    if op == "retire":
        return cap.retire(conn, name, by=by)
    if op == "rename":
        return cap.rename(conn, name, c.get("new") or "", by=by)
    if op == "capability":
        return cap.describe_capability(conn, name, what_for=c.get("what_for"),
                                       not_for=c.get("not_for"))
    if op == "settle":
        n = settle(conn, c.get("ids"))
        return {"settled": n}
    if op in ("hold", "lift", "use", "release"):
        from . import registry_run as rr
        if op == "hold":
            return rr.hold(conn, name, by=by, why=c.get("why"))
        if op == "lift":
            return rr.lift(conn, name, by=by)
        if op == "use":
            return rr.use(conn, name, by=by or "unknown", by_uid=c.get("by_uid"),
                          why=c.get("why"), hosted=bool(c.get("hosted")), here=here,
                          goal=under, made=made)
        ended = rr.release(conn, name, by=by or "unknown", by_uid=c.get("by_uid"), here=here)
        return {**cap.get(conn, name), "ended": ended}
    raise cap.RegistryError(f"unknown registry change {op!r}")


def server_change(conn, c: dict, *, by: str, computer: str | None, op_id: str,
                  age: float = 0.0, login: str | None = None) -> dict:
    """Apply one change sent to the server. `computer` is the server's verdict
    on which computer sent it (None: an assistant or a connector login);
    `login` is the id of the login that sent it, kept with what it lists.
    Returns {"said": ...}; raises Refused for a final no."""
    _ensure(conn, _SERVER_SCHEMA)
    if not isinstance(c, dict):
        raise Refused("bad registry change", 400)
    op = c.get("op")
    if op not in OPS:
        raise Refused(f"this server's FornixDB does not know the registry change {op!r}: "
                      "the server needs a newer FornixDB", 400)
    if op == "state":                       # a report, not a change: never stored as one
        return report(conn, c, computer=computer, by=by)
    # One change at a time: the same one sent twice at the same moment (two
    # processes on one computer both emptying its outbox) is applied once, and
    # the second sender gets the first one's answer.
    with _ONE_CHANGE:
        return _server_change(conn, c, op, by=by, computer=computer, op_id=op_id,
                              age=age, login=login)


_ONE_CHANGE = threading.Lock()


def _server_change(conn, c: dict, op: str, *, by: str, computer: str | None, op_id: str,
                   age: float, login: str | None) -> dict:
    done = conn.execute("SELECT answer FROM reg_op WHERE op_id = ?", (op_id,)).fetchone()
    if done:
        return json.loads(done[0])
    c = {k: v for k, v in c.items() if k != "owner"}   # not on the wire: see dispatch
    if computer is None and op in COMPUTER_ONLY:
        raise Refused({"admit": "only the owner admits, on one of the owner's computers",
                       "decline": "only the owner declines a change, on one of the owner's "
                                  "computers",
                       "remove_rule": "only the owner removes a limit line, on one of the "
                                      "owner's computers",
                       "owner_verdict": "only one of the owner's computers says how a goal "
                                        "went as the owner",
                       "admit_all": "only the owner admits, on one of the owner's computers",
                       "address": "only the computer a member lives on sets its address",
                       "hold": "only one of the owner's computers stops a member on purpose",
                       "lift": "only the owner lifts a stop or a give-up, on one of the "
                               "owner's computers",
                       }.get(op, f"'{op}' needs one of the owner's computers, not an "
                                 "assistant or a connector login"), 403)
    c = {k: v for k, v in c.items() if k != "memory_id"}   # a memory id is one store's
    c = _kept_as_written(c)
    made = time.time() - min(max(float(age or 0), 0.0), AGE_MAX)
    try:
        answer = _server_apply(conn, c, op, by=by, computer=computer, made=made,
                               login=login)
    except cap.RegistryError as e:
        raise Refused(str(e), 409) from e
    with conn:
        conn.execute("INSERT OR REPLACE INTO reg_op(op_id, at, answer) VALUES (?, ?, ?)",
                     (op_id, time.time(), json.dumps(answer, default=str)))
        conn.execute("DELETE FROM reg_op WHERE at < ?", (time.time() - OPS_KEEP,))
    return answer


def _newer_first(conn, row, made: float) -> None:
    """A change that waited never overrides one made after it."""
    if row is None:
        return
    r = conn.execute("SELECT made_at FROM reg_made WHERE uid = ?", (row["uid"],)).fetchone()
    if r and made < r[0] - AGE_SLACK:
        raise Refused(f"a newer change to {row['name']} was made "
                      f"{max(1, int((r[0] - made) // 60))} min after this one, so this one "
                      "was not applied", 409)


def _made(conn, uid, made: float) -> None:
    if uid:
        with conn:
            conn.execute("INSERT INTO reg_made(uid, made_at) VALUES (?, ?) ON CONFLICT(uid) "
                         "DO UPDATE SET made_at = MAX(made_at, excluded.made_at)", (uid, made))


def _server_apply(conn, c: dict, op: str, *, by, computer, made, login=None) -> dict:
    name = c.get("name")
    if op == "adopt":
        return adopt(conn, c, computer=computer, by=by)
    _no_ip(c.get("fields") or {})
    _no_ip(c.get("address") or {})
    if op == "address":
        _no_ip(c)
    _no_ip_said(c)
    if op == "settle":
        p = dispatch(conn, c, by)
        return {"said": f"{p['settled']} conflict(s) settled", "settled": p["settled"]}
    if op in ("goal", "verdict", "owner_verdict"):
        # about no one member, so no member's last change moves with it
        if computer is None:
            c = {k: v for k, v in c.items() if k != "by_uid"}
        g = dispatch(conn, {**c, "hosted": computer is None}, by, made=made,
                     stamp=f"owner, on {computer}" if op == "owner_verdict" else None)
        return {"said": "done", "uid": g["uid"]}
    row = _member(conn, name) if op not in ("admit_all", "capability") else None
    dropped = None
    if op == "add" and computer is None and c.get("address"):
        c = {k: v for k, v in c.items() if k != "address"}
        dropped = "; its address was not set: only the computer it lives on sets one"
    if op == "add":
        if row is not None:
            if c.get("uid") and row["uid"] == c.get("uid"):
                return {"said": f"{row['name']} is already listed"}
            _conflict(conn, "name", cap.clean_name(name), computer, c, by)
            raise Refused(f"'{cap.clean_name(name)}' is already listed by another claimant: "
                          "both are kept as a conflict for the owner", 409)
        p = dispatch(conn, c, by)
        _made(conn, p.get("uid"), made)
        # a computer's token has a login id too: what one of the owner's
        # computers lists is the computer's, never a login's
        mark = _COMPUTER + computer if computer else (str(login) if login else None)
        if mark and p.get("uid"):
            with conn:
                conn.execute("INSERT OR REPLACE INTO reg_login(uid, login) VALUES (?, ?)",
                             (p["uid"], mark))
        return {"said": f"listed {p['name']}" + (dropped or ""),
                **({"address_dropped": True} if dropped else {})}
    if op in ("set", "address", "seen", "record", "admit", "retire", "rename",
              "decline", "use", "release", "hold", "lift", "remove_rule") and row is None:
        raise Refused(f"no member named '{cap.clean_name(name)}' on the server", 409)
    if op == "address":
        home = _home(row)
        if home and home != computer:
            _conflict(conn, "address", row["name"], computer, c, by)
            raise Refused(f"only {home}, where {row['name']} lives, sets its address: this "
                          "claim is kept as a conflict for the owner", 409)
    if op in ("set", "address", "admit", "retire", "rename", "decline", "hold", "lift",
              "remove_rule"):
        _newer_first(conn, row, made)
    if op in ("use", "release", "record") and computer is None:
        # a login is not a member: what it claims to be is loop 4's
        c = {k: v for k, v in c.items() if k != "by_uid"}
    if op == "use":                 # the server's word, never the sender's
        c = {**c, "hosted": computer is None}
    if op == "lift":
        by = f"owner, on {computer}"
    if op == "admit_all":
        for n in c.get("names") or []:
            _newer_first(conn, _member(conn, n), made)
    if op == "decline" and "seen" not in c:
        # a decline answers what the owner was shown: without it, it could
        # turn down a change nobody saw
        raise Refused(f"a decline must say which change it answers: run `registry decline "
                      f"{row['name']}` on one of the owner's computers", 400)
    if op in ("admit", "decline") and "seen" in c:
        # the owner answered what their screen showed: a change that came in
        # since is neither admitted nor declined with it
        cur = (cap.get(conn, row["name"]).get("pending") or {}).get("changes")
        if (cur or None) != (c.get("seen") or None):
            raise Refused(f"the change waiting on {row['name']} is not the one you were "
                          f"shown: run `registry {op} {row['name']}` again to see it", 409)
    if op in ("admit", "admit_all", "decline", "remove_rule"):
        by = f"owner, on {computer}"
    # not one of the owner's computers: on an admitted member, or a proposed one
    # another login made, every field waits for the owner (start lines included)
    hold = op == "set" and computer is None and (
        row["status"] == "confirmed" or not _same_login(conn, row, by, login))
    p = dispatch(conn, c, by, hold=hold, made=made)
    if hold:
        return {"said": "proposed: the change waits for the owner's admission",
                "name": p.get("name"), "pending": True}
    if op == "admit":
        _settled(conn, row["name"])
        if p.get("name") and p["name"] != row["name"]:     # an admitted rename
            _settled(conn, p["name"])
    if op == "admit_all":
        for n in p.get("admitted", []):
            _settled(conn, n)
        return {"said": f"admitted {len(p['admitted'])}", "failed": p.get("failed")}
    if op == "release":
        return {"said": "done", "name": p.get("name"), "ended": bool(p.get("ended"))}
    if op == "hold" and p.get("already"):
        return {"said": "it was already stopped on purpose", "name": p.get("name"),
                "already": True}
    # these change nothing on the member itself: a stop, a set or an admission
    # that waited offline is not older than they are
    if row is not None and op not in ("decline", "use", "seen", "record"):
        _made(conn, row["uid"], made)
    return {"said": "done", "name": p.get("name")}


_COMPUTER = "computer:"     # reg_login's mark for a member one of the owner's computers listed


def _same_login(conn, row, by, login) -> bool:
    """Did the login sending this change list the member? By the login's id
    when the server kept it; a member a computer listed belongs to no login;
    only for a member listed before the server kept either, by the name in
    the writer stamps."""
    r = conn.execute("SELECT login FROM reg_login WHERE uid = ?", (row["uid"],)).fetchone()
    if r is not None:
        return login is not None and not r[0].startswith(_COMPUTER) and r[0] == str(login)
    return _login(row["created_by"]) == _login(by)


def _by_a_computer(conn, uid) -> bool:
    r = conn.execute("SELECT login FROM reg_login WHERE uid = ?", (uid,)).fetchone()
    return bool(r and r[0].startswith(_COMPUTER))


def _login(by) -> str:
    """The login a writer stamp names: the server writes "given [LOGIN]" for
    /registry and the bare login name for its MCP tools."""
    s = str(by or "")
    m = re.search(r"\[([^\]]+)\]\s*$", s)
    return (m.group(1) if m else s).strip().lower()


def _settled(conn, name: str) -> None:
    """The owner admitted this member: claims to its name are decided."""
    with conn:
        conn.execute("DELETE FROM reg_conflict WHERE kind = 'name' AND name = ?", (name,))


# ------------------------------------------------------------- state reports

_STATE_COLS = ("session_id", "reach", "started_at", "last_active", "checked_at", "ended_at")


def report(conn, c: dict, *, computer: str | None, by: str) -> dict:
    """A computer's report of its own members' up and down. It replaces what
    that computer reported before. Only a computer's own token may report,
    and only about members that live on it."""
    if computer is None:
        raise Refused("only one of the owner's computers reports up and down", 403)
    named = cap.computer_slug(c.get("computer") or "")
    if named and named != computer:
        _conflict(conn, "state", None, named, {"reported_by": computer,
                                              "rows": len(c.get("rows") or [])}, by)
        raise Refused(f"this token belongs to {computer}, not {named}: the report is kept "
                      "as a conflict for the owner", 409)
    shift = time.time() - float(c.get("now") or time.time())
    kept, odd = 0, 0
    with conn:
        conn.execute("DELETE FROM reg_remote_state WHERE computer = ?", (computer,))
        for r in c.get("rows") or []:
            if not isinstance(r, dict):
                continue
            row = conn.execute("SELECT * FROM reg_provider WHERE uid = ?",
                               (r.get("uid"),)).fetchone()
            if row is None:
                continue
            home = _home(row)
            if home and home != computer:
                odd += 1
                _conflict_row(conn, "state", row["name"], computer, r, by)
                continue
            vals = [r.get(k) + shift if k not in ("session_id", "reach")
                    and isinstance(r.get(k), (int, float)) else r.get(k)
                    for k in _STATE_COLS]
            conn.execute("INSERT OR REPLACE INTO reg_remote_state(computer, uid, session_id, "
                         "reach, started_at, last_active, checked_at, ended_at) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (computer, row["uid"], *vals))
            kept += 1
        if "runs" in c:                 # loop 2: an older client sends none
            conn.execute("DELETE FROM reg_remote_run WHERE computer = ?", (computer,))
            for r in c.get("runs") or []:
                if not isinstance(r, dict) or r.get("what") not in ("starting", "not-now"):
                    continue
                row = conn.execute("SELECT * FROM reg_provider WHERE uid = ?",
                                   (r.get("uid"),)).fetchone()
                if row is None:
                    continue
                home = _home(row)
                if home and home != computer:
                    odd += 1
                    _conflict_row(conn, "state", row["name"], computer, r, by)
                    continue
                if not isinstance(r.get("at"), (int, float)):
                    continue
                conn.execute("INSERT INTO reg_remote_run(computer, uid, what, by, for_whom, "
                             "why, at, lifts) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                             (computer, row["uid"], r["what"], _clean(r.get("by")),
                              _clean(r.get("for_whom")), _clean(r.get("why")),
                              r["at"] + shift, int(r.get("lifts") or 0)))
        conn.execute("INSERT OR REPLACE INTO reg_computer(computer, reported_at, by) "
                     "VALUES (?, ?, ?)", (computer, time.time(), (by or "")[:100]))
    return {"said": f"{kept} state(s) kept" + (f", {odd} about another computer kept as "
                                                  "conflicts" if odd else "")}


def _clean(v, most: int = 200):
    """A reported row's text. One that holds an IP address or a credential is
    left empty; the row itself stays, or a give-up would be lost elsewhere."""
    if v is None or ip_in(v):
        return None
    try:
        cap._no_secret("text", str(v))
    except cap.RegistryError:
        return None
    return str(v)[:most]


def state_rows(conn) -> list[dict]:
    """This computer's own members' up and down, for a report."""
    if not _has(conn, "reg_state"):
        return []
    return [dict(r) for r in conn.execute(
        "SELECT p.uid, s.session_id, s.reach, s.started_at, s.last_active, s.checked_at, "
        "s.ended_at FROM reg_state s JOIN reg_provider p ON p.id = s.provider_id")]


# ------------------------------------------------------------- snapshot

def _rows(conn, table: str) -> dict:
    cur = conn.execute(f"SELECT * FROM {table}")       # table names are ours, not input
    return {"cols": [d[0] for d in cur.description], "rows": [list(r) for r in cur]}


def snapshot(conn) -> dict:
    """The server's registry, whole: member tables as rows, every computer's
    reported state and when it last reported, and open conflicts."""
    if not cap.has_registry(conn):
        return {"format": FORMAT, "now": time.time(), "tables": {}, "remote_state": [],
                "computers": [], "conflicts": []}
    _ensure(conn, _SERVER_SCHEMA)
    began = not conn.in_transaction
    if began:
        conn.execute("BEGIN")               # every table from one moment
    try:
        return {
            "format": FORMAT, "now": time.time(),
            "tables": {t: _rows(conn, t) for t in MIRRORED},
            "remote_state": [dict(r) for r in conn.execute("SELECT * FROM reg_remote_state")],
            "computers": [dict(r) for r in conn.execute("SELECT * FROM reg_computer")],
            "remote_runs": [dict(r) for r in conn.execute(
                "SELECT computer, uid, what, by, for_whom, why, at, lifts "
                "FROM reg_remote_run ORDER BY at")],
            "conflicts": [dict(r) for r in conn.execute(
                "SELECT * FROM reg_conflict ORDER BY id DESC LIMIT ?", (CONFLICTS_SENT,))],
        }
    finally:
        if began:
            conn.rollback()


def _cols(conn, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def replace_mirror(conn, snap: dict, here: str | None, url: str | None = None) -> None:
    """Make this computer's registry tables the server's copy, in one write.
    This computer's live sessions (`reg_state`) stay, re-linked by uid; other
    computers' states go to `reg_remote_state`."""
    if int(snap.get("format") or 0) > FORMAT:
        raise Unreachable("this computer needs a newer FornixDB to read the server's "
                          f"registry (its format is {snap.get('format')})")
    _ensure(conn, _CLIENT_SCHEMA)
    shift = time.time() - float(snap.get("now") or time.time())
    here = cap.computer_slug(here) if here else None

    def moved(v):               # a server's time, on this computer's clock
        return v + shift if isinstance(v, (int, float)) else v
    # the times compared with this computer's own clock
    timed = {"reg_use": ("began", "renewed", "ended"), "reg_provider": ("held_at",),
             "reg_goal": ("began", "touched", "closed")}
    with cap._writing(conn):
        live = conn.execute("SELECT p.uid, s.* FROM reg_state s JOIN reg_provider p "
                            "ON p.id = s.provider_id").fetchall()
        for t in ("reg_state", "reg_event", *reversed(MIRRORED)):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("DELETE FROM reg_fts")
        for t in MIRRORED:
            got = (snap.get("tables") or {}).get(t)
            if not got:
                continue
            mine = set(_cols(conn, t))
            keep = [i for i, c in enumerate(got["cols"]) if c in mine]
            cols = [got["cols"][i] for i in keep]
            if not cols:
                continue
            conn.executemany(
                f"INSERT OR REPLACE INTO {t}({', '.join(cols)}) "
                f"VALUES ({', '.join('?' * len(cols))})",
                [[moved(r[i]) if got["cols"][i] in timed.get(t, ()) else r[i]
                  for i in keep] for r in got["rows"]])
        by_uid = {r[1]: r[0] for r in conn.execute("SELECT id, uid FROM reg_provider")}
        for s in live:
            pid = by_uid.get(s["uid"])
            if pid is not None:
                conn.execute("INSERT OR REPLACE INTO reg_state(provider_id, session_id, reach, "
                             "started_at, last_active, checked_at, ended_at) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (pid, s["session_id"], s["reach"], s["started_at"],
                              s["last_active"], s["checked_at"], s["ended_at"]))
        for pid in by_uid.values():
            cap._reindex(conn, pid)

        conn.execute("DELETE FROM reg_remote_state")
        for r in snap.get("remote_state") or []:
            if here and r.get("computer") == here:
                continue                    # this computer knows its own better
            conn.execute("INSERT OR REPLACE INTO reg_remote_state(computer, uid, session_id, "
                         "reach, started_at, last_active, checked_at, ended_at) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (r.get("computer"), r.get("uid"), r.get("session_id"), r.get("reach"),
                          moved(r.get("started_at")), moved(r.get("last_active")),
                          moved(r.get("checked_at")), moved(r.get("ended_at"))))
        conn.execute("DELETE FROM reg_remote_run")
        for r in snap.get("remote_runs") or []:
            if here and r.get("computer") == here:
                continue                    # this computer's own record is reg_run
            if not isinstance(r.get("at"), (int, float)):
                continue
            conn.execute("INSERT INTO reg_remote_run(computer, uid, what, by, for_whom, why, "
                         "at, lifts) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (r.get("computer"), r.get("uid"), r.get("what"), r.get("by"),
                          r.get("for_whom"), r.get("why"), moved(r["at"]),
                          int(r.get("lifts") or 0)))
        conn.execute("DELETE FROM reg_computer")
        for r in snap.get("computers") or []:
            conn.execute("INSERT OR REPLACE INTO reg_computer(computer, reported_at, by) "
                         "VALUES (?, ?, ?)", (r.get("computer"), moved(r.get("reported_at")),
                                              r.get("by")))
        conn.execute("DELETE FROM reg_conflict")
        for r in snap.get("conflicts") or []:      # the server's id: `settle N` names it
            conn.execute("INSERT INTO reg_conflict(id, kind, name, computer, claim, by, at, n) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (r.get("id"), r.get("kind"), r.get("name"), r.get("computer"),
                          r.get("claim") or "{}", r.get("by"), moved(r.get("at")),
                          int(r.get("n") or 1)))
        now = time.time()
        conn.execute("INSERT INTO reg_mirror(one, url, fetched_at, tried, problem) "
                     "VALUES (1, ?, ?, ?, NULL) ON CONFLICT(one) DO UPDATE SET "
                     "url = COALESCE(excluded.url, url), fetched_at = excluded.fetched_at, "
                     "tried = excluded.tried, problem = NULL", (_url(url), now, now))


# ------------------------------------------------------------- moving up, once

def local_tables(conn) -> dict:
    return {t: _rows(conn, t) for t in MIRRORED} if cap.has_registry(conn) else {}


def _move_aside(conn, name: str, computer: str, by: str) -> str | None:
    """On a first move-up, a member the owner admitted on that computer keeps
    its name over a mere proposal a connector made before the move: the
    proposal stays, under NAME-proposed, and a conflict tells the owner. Never
    an admitted member, never one known by that name only as an alias, and
    never a proposal one of the owner's computers made. Returns the name it
    moved to. Does not commit."""
    r = conn.execute("SELECT id, uid FROM reg_provider WHERE name = ? AND status = 'proposed'",
                     (name,)).fetchone()
    if r is None or _by_a_computer(conn, r[1]):
        return None
    new = None
    for i in range(1, 100):
        suffix = "-proposed" + (f"-{i}" if i > 1 else "")
        cand = name[:cap.NAME_MAX - len(suffix)] + suffix
        if cand == name:
            continue
        taken = conn.execute("SELECT 1 FROM reg_provider WHERE name = ? UNION ALL "
                             "SELECT 1 FROM reg_alias WHERE alias = ?",
                             (cand, cand)).fetchone()
        if not taken:
            new = cand
            break
    if new is None:
        return None                         # left as it is: the name stays a conflict
    conn.execute("UPDATE reg_provider SET name = ? WHERE id = ?", (new, r[0]))
    cap._reindex(conn, r[0])
    cap._event(conn, r[0], f"renamed from {name}: the member the owner admitted on "
                           f"{computer} holds that name", by)
    # an earlier try's claim on the name is answered now
    conn.execute("DELETE FROM reg_conflict WHERE kind = 'name' AND name = ? "
                 "AND IFNULL(computer, '') = IFNULL(?, '')", (name, computer))
    _conflict_row(conn, "aside", new, computer, {"was": name, "now": new}, by)
    return new


def _adopt_goal(conn, r: dict, computer: str) -> str | None:
    """A goal kept before this computer had a server. Its writers gain their
    computer, as every writer does here; a text the server may not hold is left
    out and the goal stays. Returns its uid. Does not commit."""
    from . import registry_goal as rg

    def who(v):
        s = _clean(v, 100) or "unknown"
        return s if s.endswith("]") else f"{s} [{computer}]"

    def when(v):
        return v if isinstance(v, (int, float)) else None
    uid = _goal_uid({"goal": r.get("uid")})
    if not uid or when(r.get("began")) is None:
        return None
    try:
        given = json.loads(r.get("verdicts") or "[]")
    except (ValueError, TypeError):
        given = []
    vs = [{"result": v["result"], "at": when(v.get("at")) or r["began"],
           "by": f"owner, on {computer}" if v.get("owner") else who(v.get("by")),
           "note": _clean(v.get("note")), "check": _clean(v.get("check")),
           **{k: True for k in ("owner", "arranger") if v.get(k)}}
          for v in given if isinstance(v, dict) and v.get("result") in rg.RESULTS]
    conn.execute("INSERT OR IGNORE INTO reg_goal(uid, goal, by, by_uid, hosted, began, touched, "
                 "closed, verdicts) VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?)",
                 (uid, _clean(r.get("goal")) or "(its line held an IP address or a credential)",
                  who(r.get("by")), r.get("by_uid"), r["began"],
                  when(r.get("touched")) or r["began"], when(r.get("closed")), json.dumps(vs)))
    return uid


def adopt(conn, c: dict, *, computer: str | None, by: str) -> dict:
    """A computer's own registry arrives. To a server with no members it moves
    up as it is: admitted members stay admitted, recorded as admitted on that
    computer. To a server that has members, the ones it lacks arrive as
    proposals, and a name it already has under another identity is a
    conflict, not a merge. A member holding an IP address is refused."""
    if computer is None:
        raise Refused("only one of the owner's computers moves its registry up", 403)
    named = cap.computer_slug(c.get("computer") or "")
    if named and named != computer:
        raise Refused(f"this token belongs to {computer}, not {named}", 409)
    tables = c.get("tables") or {}
    _ensure(conn, _SERVER_SCHEMA)
    # first: no other computer has moved up (this one may come back after
    # fixing a refused member). What the owner admitted on the server before
    # any move was admitted on one of the owner's computers too, so it does not
    # turn this computer's admitted members into proposals; a connector's
    # proposal never counts
    moved_from = {r[0] for r in conn.execute("SELECT computer FROM reg_moved")}
    first = moved_from <= {computer}

    def rows(t):
        got = tables.get(t) or {}
        cols = got.get("cols") or []
        return [dict(zip(cols, r)) for r in got.get("rows") or []]

    def child_rows(t, old_pid):
        return [r for r in rows(t) if r.get("provider_id") == old_pid]

    out = {"moved": 0, "proposed": 0, "conflicts": 0, "refused": []}
    prov_cols = set(_cols(conn, "reg_provider")) - {"id"}
    with cap._writing(conn):
        conn.execute("INSERT OR IGNORE INTO reg_moved(computer, at) VALUES (?, ?)",
                     (computer, time.time()))
        caps_by_old = {r["id"]: r for r in rows("reg_capability")}
        for r in rows("reg_super"):
            conn.execute("INSERT OR IGNORE INTO reg_super(name, what, by, at) "
                         "VALUES (?, ?, ?, ?)", (r.get("name"), r.get("what"), r.get("by"),
                                                 r.get("at") or time.time()))
        goals = {g for r in rows("reg_goal") if (g := _adopt_goal(conn, r, computer))}
        for p in rows("reg_provider"):
            old = p.get("id")
            if conn.execute("SELECT 1 FROM reg_provider WHERE uid = ?",
                            (p.get("uid"),)).fetchone():
                continue                    # the same member: nothing to do
            addrs = child_rows("reg_address", old)
            if any(ip_in(p.get(k)) for k in _ADDRESS_FIELDS) or \
                    any(ip_in(a.get("endpoint")) for a in addrs):
                out["refused"].append(f"{p.get('name')}: holds an IP address")
                continue
            n = cap.clean_name(p.get("name"))
            if first and p.get("status") == "confirmed":
                aside = _move_aside(conn, n, computer, by)
                if aside:
                    out["aside"] = out.get("aside", 0) + 1
            if cap._pid(conn, n) is not None:
                _conflict_row(conn, "name", n, computer, p, by)
                out["conflicts"] += 1
                continue
            vals = {k: v for k, v in p.items() if k in prov_cols}
            if first:
                if vals.get("status") == "confirmed":
                    vals["confirmed_by"] = f"{vals.get('confirmed_by') or 'owner'}, " \
                                           f"admitted on {computer}"
                out["moved"] += 1
            else:
                if vals.get("status") == "confirmed":
                    vals["status"] = "proposed"
                    vals["confirmed_by"] = vals["confirmed_at"] = None
                    rules = json.loads(vals.get("rules") or "[]")
                    for i in rules:
                        if isinstance(i, dict) and i.get("as") == "root":
                            i["as"] = "suggested"
                    vals["rules"] = json.dumps(rules)
                # a proposal keeps nothing and is stopped by nobody yet
                for k in ("keeper", "held_by", "held_at", "held_why", "lifts"):
                    vals.pop(k, None)
                out["proposed"] += 1
            ks = list(vals)
            pid = conn.execute(f"INSERT INTO reg_provider({', '.join(ks)}) "
                               f"VALUES ({', '.join('?' * len(ks))})",
                               [vals[k] for k in ks]).lastrowid
            if vals.get("uid"):
                conn.execute("INSERT OR REPLACE INTO reg_login(uid, login) VALUES (?, ?)",
                             (vals["uid"], _COMPUTER + computer))
            for a in child_rows("reg_alias", old):
                conn.execute("INSERT OR IGNORE INTO reg_alias(alias, provider_id) VALUES (?, ?)",
                             (a.get("alias"), pid))
            for o in child_rows("reg_offer", old):
                cr = caps_by_old.get(o.get("capability_id"))
                if not cr:
                    continue
                conn.execute("INSERT OR IGNORE INTO reg_capability(name, what_for, not_for) "
                             "VALUES (?, ?, ?)", (cr.get("name"), cr.get("what_for"),
                                                  cr.get("not_for")))
                cid = conn.execute("SELECT id FROM reg_capability WHERE name = ?",
                                   (cr.get("name"),)).fetchone()[0]
                conn.execute("INSERT OR IGNORE INTO reg_offer VALUES (?, ?)", (pid, cid))
            for a in addrs:
                conn.execute("INSERT OR IGNORE INTO reg_address(provider_id, method, computer, "
                             "endpoint, set_by, set_at, seen_at, seen_by) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                             (pid, a.get("method"), a.get("computer"), a.get("endpoint"),
                              a.get("set_by"), a.get("set_at") or time.time(),
                              a.get("seen_at"), a.get("seen_by")))
            for rc in child_rows("reg_record", old):
                conn.execute("INSERT INTO reg_record(provider_id, at, by, request, outcome, "
                             "rule_cited, note, model_version, goal) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (pid, rc.get("at"), rc.get("by"),
                              _clean(rc.get("request")) or cap.NOT_SAID,
                              rc.get("outcome"), rc.get("rule_cited") or 0,
                              _clean(rc.get("note")), rc.get("model_version"),
                              rc.get("goal") if rc.get("goal") in goals else None))
            for pe in child_rows("reg_pending", old):
                try:
                    waits = cap.clean_pending(json.loads(pe.get("changes") or "{}"))
                except ValueError:          # RegistryError too: not a change this store knows
                    cap._event(conn, pid, "a waiting change was not moved up: it could not "
                                          "be read", by)
                    continue
                conn.execute("INSERT OR REPLACE INTO reg_pending VALUES (?, ?, ?, ?)",
                             (pid, json.dumps(waits), pe.get("by"), pe.get("at")))
            cap._event(conn, pid, f"moved up from {computer}", by)
            cap._reindex(conn, pid)
    out["said"] = (f"{out['moved']} moved up as they were, {out['proposed']} offered as "
                   f"proposals, {out['conflicts']} kept as conflicts"
                   + (f", {out['aside']} proposal(s) renamed to make way"
                      if out.get("aside") else ""))
    return out


# ------------------------------------------------------------- the client

def server_of(store_conn) -> dict | None:
    """The sync settings of the store a command runs on (the registry itself
    may sit in the shared tier, which has none)."""
    from .tasks import _server_of
    try:
        return _server_of(store_conn) if store_conn is not None else None
    except Exception:
        return None


def _post(cfg: dict, body: dict, timeout: float) -> dict:
    from .remote import RemoteClient, RemoteError
    try:
        rc = RemoteClient(cfg["url"], cfg["token"], ca_file=cfg.get("ca_file"),
                          insecure_lan=bool(cfg.get("insecure_lan")))
        out = rc.hook("/registry", body, timeout=timeout)
    except RemoteError as e:
        s = str(e)
        no = re.match(r"server said (400|403|409) (.+)", s, re.S)
        if no and "change" in body:
            raise Refused(_said_error(no[2]), int(no[1])) from e
        if s.startswith("server said 404"):
            s = f"the server needs FornixDB {NEEDS} or later for a shared registry"
        raise Unreachable(s) from e
    except (OSError, ValueError) as e:
        raise Unreachable(str(e)) from e
    if not isinstance(out, dict):
        raise Unreachable("the server's answer was not a registry")
    return out


def _said_error(s: str) -> str:
    try:
        d = json.loads(s)
        return str(d.get("error") or s) if isinstance(d, dict) else s
    except ValueError:
        return s.strip()


def _url(u) -> str | None:
    return str(u).strip().rstrip("/") or None if u else None


def mirror_of(conn) -> str | None:
    """The server this computer's registry is a copy of, or None."""
    if conn is None or not _has(conn, "reg_mirror"):
        return None
    r = conn.execute("SELECT url FROM reg_mirror").fetchone()
    return _url(r[0]) if r else None


def check_writable(conn, cfg: dict | None) -> None:
    """A registry that is a copy of a server's is changed only from a store
    that syncs to that server: anything else would change the copy alone,
    and the next fetch would take the change away without a word."""
    url = mirror_of(conn)
    if url and (cfg is None or _url(cfg.get("url")) != url):
        raise cap.RegistryError(f"this computer's registry is a copy of the one on {url}; "
                                "change it from a store that syncs there")


def _mirror(conn) -> sqlite3.Row | None:
    _ensure(conn, _CLIENT_SCHEMA)
    return conn.execute("SELECT * FROM reg_mirror").fetchone()


def flush(conn, cfg: dict, *, timeout: float = 15, only: str | None = None) -> dict:
    """Send what waits, oldest first. Raises Unreachable at the first failure
    (the rest stays, in order) and Refused when the server refuses the change
    `only`; any other refused change is kept with its reason until shown."""
    from .remote import passing_refusal
    mine: dict = {}
    if not _has(conn, "reg_outbox"):
        return mine
    for r in conn.execute("SELECT * FROM reg_outbox WHERE error IS NULL "
                          "ORDER BY id").fetchall():
        body = {**json.loads(r["body"]), "op_id": r["op_id"],
                "age": max(0.0, time.time() - r["at"])}
        try:
            out = _post(cfg, body, timeout)
        except Refused as e:
            if r["op_id"] != only and passing_refusal(str(e)):
                raise Blocked(str(e)) from e
            with conn:
                if r["op_id"] == only:
                    conn.execute("DELETE FROM reg_outbox WHERE id = ?", (r["id"],))
                else:
                    conn.execute("UPDATE reg_outbox SET error = ? WHERE id = ?",
                                 (str(e)[:300], r["id"]))
            if r["op_id"] == only:
                raise
            continue
        with conn:
            conn.execute("DELETE FROM reg_outbox WHERE id = ?", (r["id"],))
        if r["op_id"] == only:
            mine = out
    return mine


def fixed_places(c: dict) -> dict:
    """A location is resolved only on the computer where it is typed: here,
    once. What is applied here and what is sent are the same cleaned places,
    marked so no other copy resolves a folder again against its own home."""
    f = c.get("fields")
    if not isinstance(f, dict) or f.get("location") is None:
        return c
    loc = [{**p, "fixed": True} for p in cap._location(f["location"])]
    return {**c, "fields": {**f, "location": loc}}


def _kept_as_written(c: dict) -> dict:
    """On the server nothing is typed: a place that arrives unmarked (from a
    connector or an assistant) is kept as written, not resolved against the
    server's home. `~/work/x` stays `~/work/x`."""
    f = c.get("fields")
    if not isinstance(f, dict) or not isinstance(f.get("location"), list):
        return c
    loc = []
    for p in f["location"]:
        if isinstance(p, dict):
            loc.append({**p, "fixed": True})
        else:
            k, sep, v = str(p).partition("=")
            loc.append({"kind": k, "value": v, "fixed": True} if sep else p)
    return {**c, "fields": {**f, "location": loc}}


def change(conn, cfg: dict | None, c: dict, *, by: str | None,
           timeout: float = 15, here: str | None = None) -> tuple[dict, str | None]:
    """Make one change wherever the copy is: (result, note). The change is
    applied here at once (lookups see it offline); with a server it is also
    queued and sent. `note` says when it waits to be sent, or that the
    server refused it."""
    if c.get("op") in ("add", "goal") and not c.get("uid"):
        c = {**c, "uid": uuid.uuid4().hex}   # one identity on every copy
    c = fixed_places(c)
    check_writable(conn, cfg)
    if cfg is not None:
        try:
            _no_ip_said(c, quote=True)
        except Refused as e:
            raise cap.RegistryError(str(e)) from e
    try:
        res = dispatch(conn, c, by, here=here)
    except cap.RegistryError:
        # a change held on the server may not have reached this copy yet: the
        # server decides whether one is waiting, and the next fetch shows it
        if c.get("op") != "decline" or cfg is None:
            raise
        res = cap.get(conn, c.get("name") or "")
    if cfg is None:
        return res, None
    _ensure(conn, _CLIENT_SCHEMA)
    op = uuid.uuid4().hex
    with conn:
        conn.execute("INSERT INTO reg_outbox(op_id, body, at) VALUES (?, ?, ?)",
                     (op, json.dumps({"change": c, "by": by}), time.time()))
    try:
        try:                                # members not yet moved up go first
            _adopt_once(conn, cfg, here, timeout)
        except Refused:
            pass                            # the send below says what is wrong
        out = flush(conn, cfg, timeout=timeout, only=op)
        if out.get("ended"):                # the server knew of a use this copy lacked
            res = {**res, "ended": True}
        if c.get("op") == "admit_all" and out.get("failed"):
            bad = [tuple(x) for x in out["failed"]]     # the server's word counts
            res = {"admitted": [n for n in res["admitted"] if n not in dict(bad)],
                   "failed": [x for x in res["failed"] if x[0] not in dict(bad)] + bad}
            try:
                fetch(conn, cfg, here=here, timeout=timeout)
            except Unreachable:
                pass                         # right at the next fetch
    except Unreachable as e:
        return res, f"kept on this computer, sent when the server answers ({e})"
    except Refused as e:
        note = f"the server refused it: {e}"
        try:                                 # put this computer's copy back
            fetch(conn, cfg, here=here, timeout=timeout)
        except Unreachable:
            note += "; this computer's copy is put right at the next fetch"
        return res, note
    if c.get("op") == "hold" and bool(out.get("already")) != bool(res.get("already")):
        # stopped, or lifted, elsewhere since this copy was made: show that
        try:
            fetch(conn, cfg, here=here, timeout=timeout)
            res = {**cap.get(conn, c.get("name")), "already": bool(out.get("already"))}
        except Unreachable:
            pass                             # right at the next fetch
    return res, None


def refused(conn) -> list[dict]:
    """Waiting changes the server refused, once each: shown, then dropped."""
    if not _has(conn, "reg_outbox"):
        return []
    rows = conn.execute("SELECT * FROM reg_outbox WHERE error IS NOT NULL").fetchall()
    if rows:
        with conn:
            conn.executemany("DELETE FROM reg_outbox WHERE id = ?", [(r["id"],) for r in rows])
    return [{"change": json.loads(r["body"])["change"], "why": r["error"]} for r in rows]


def refused_lines(rows: list[dict]) -> list[str]:
    from .registry_goal import handle

    def about(c):
        return c.get("name") or (handle(c["uid"]) if c.get("uid") else "")
    return [f"registry: the server refused a change made earlier "
            f"({' '.join(filter(None, (r['change'].get('op'), about(r['change']))))}): "
            f"{r['why']}" for r in rows]


def _waiting_adds(conn) -> set:
    """Members added here whose change still waits in the outbox."""
    if not _has(conn, "reg_outbox"):
        return set()
    out = set()
    for (body,) in conn.execute("SELECT body FROM reg_outbox WHERE error IS NULL"):
        c = (json.loads(body) or {}).get("change") or {}
        if c.get("op") == "add" and c.get("uid"):
            out.add(c["uid"])
    return out


def _waiting_goals(conn) -> set:
    """Goals opened here whose change still waits in the outbox."""
    if not _has(conn, "reg_outbox"):
        return set()
    cs = [(json.loads(b) or {}).get("change") or {} for (b,) in
          conn.execute("SELECT body FROM reg_outbox WHERE error IS NULL")]
    return {c["uid"] for c in cs if c.get("op") == "goal" and c.get("uid")}


def _adopt_once(conn, cfg: dict, here: str | None, timeout: float) -> None:
    """The first fetch from a server: this computer's own members go up."""
    m = _mirror(conn)
    if m and m["adopted"] == cfg.get("url"):
        return
    tables = local_tables(conn)
    waiting = _waiting_adds(conn)           # those go up as the changes they are
    prov = tables.get("reg_provider")
    if prov and waiting:
        i = prov["cols"].index("uid")
        prov["rows"] = [r for r in prov["rows"] if r[i] not in waiting]
    waiting = _waiting_goals(conn)          # the same for goals, and their parts
    for t, col in (("reg_goal", "uid"), ("reg_record", "goal")):
        if waiting and tables.get(t):
            i = tables[t]["cols"].index(col)
            tables[t]["rows"] = [r for r in tables[t]["rows"] if r[i] not in waiting]
    if any(tables.get(t, {}).get("rows") for t in ("reg_provider", "reg_goal")):
        out = _post(cfg, {"change": {"op": "adopt", "computer": here, "tables": tables},
                          "op_id": uuid.uuid4().hex, "age": 0}, timeout)
        if out.get("refused"):
            # the fetch would drop them from this copy: leave it alone until fixed
            raise Unreachable("these members were not moved up, so this computer keeps its "
                              "own copy: " + "; ".join(map(str, out["refused"]))
                              + ". Replace the IP address with a host name or a session "
                              "name (`registry set NAME ...`), and the next fetch moves them")
    with conn:
        conn.execute("INSERT INTO reg_mirror(one, adopted) VALUES (1, ?) ON CONFLICT(one) "
                     "DO UPDATE SET adopted = excluded.adopted", (cfg.get("url"),))


def fetch(conn, cfg: dict, *, here: str | None, timeout: float = 15,
          report_state: bool = True) -> None:
    """Move up once, send what waits, report this computer's state, then make
    the mirror the server's copy. Raises Unreachable; the mirror then stays.
    A computer with no registry gets one only when the server has members:
    one that never used a registry pays only for the question."""
    other = mirror_of(conn)
    if other and other != _url(cfg.get("url")):
        raise WrongServer(f"this computer's registry is a copy of the one on {other}, not "
                          f"{_url(cfg.get('url'))}: two servers can't share one copy")
    if not cap.has_registry(conn):
        snap = _post(cfg, {"list": True}, timeout)
        if not ((snap.get("tables") or {}).get("reg_provider") or {}).get("rows"):
            return
        replace_mirror(conn, snap, here, cfg.get("url"))
        with conn:
            conn.execute("UPDATE reg_mirror SET adopted = ?", (cfg.get("url"),))
        return
    try:
        _adopt_once(conn, cfg, here, timeout)
    except Refused as e:
        raise Unreachable(f"this computer's members could not be moved up: {e}") from e
    try:
        flush(conn, cfg, timeout=timeout)
    except Blocked:
        pass                                # what waits goes on waiting; it can still be read
    if report_state:
        try:
            from .registry_run import run_rows
            _post(cfg, {"change": {"op": "state", "computer": here, "now": time.time(),
                                   "rows": state_rows(conn), "runs": run_rows(conn)},
                        "op_id": uuid.uuid4().hex, "age": 0}, timeout)
        except Refused:
            pass                            # not a computer's token: it only reads
    snap = _post(cfg, {"list": True}, timeout)
    if not isinstance(snap.get("tables"), dict):
        raise Unreachable("the server's answer was not a registry")
    replace_mirror(conn, snap, here, cfg.get("url"))


def _note_problem(conn, problem: str) -> None:
    with conn:
        conn.execute("INSERT INTO reg_mirror(one, tried, problem) VALUES (1, ?, ?) "
                     "ON CONFLICT(one) DO UPDATE SET tried = excluded.tried, "
                     "problem = excluded.problem", (time.time(), problem[:300]))


def stale_note(conn, problem: str | None = None) -> str | None:
    m = _mirror(conn)
    problem = problem or (m["problem"] if m else None)
    if not problem:
        return None
    if m and m["fetched_at"]:
        return (f"as of {cap._ago(m['fetched_at']).replace('just now', 'moments ago')}; "
                f"the server was not reached ({problem})")
    return f"this computer's own copy; the server was not reached ({problem})"


def ready(conn, cfg: dict | None, *, here: str | None, stores=(), look: bool = True,
          fetch: bool = True) -> str | None:
    """Before an answer that depends on what is up: mark up and down from this
    computer's own list of sessions, fetch the server's copy, then mark again.
    Before, so the fetch reports what runs now; after, because a fetch can
    bring members this computer has not seen yet (its first one brings them
    all), and they must not show as not running when their session is up.
    `stores`: this session's store connections. Returns the line that says
    the copy is old, if any."""
    from .adapters.claude_code_sessions import observe_now
    if look and cap.has_registry(conn):
        observe_now(conn, *stores)
    stale = refresh(conn, cfg, here=here) if fetch else None
    if look and cap.has_registry(conn):
        observe_now(conn, *stores)
    return stale


COPY_AGE_SHOWN = 300           # a store that can't fetch: say the copy's age past this


def _copy_age(conn) -> str | None:
    """A store with no sync settings reads a copy it can't bring up to date:
    say how old it is, once that matters."""
    try:
        url = mirror_of(conn)
        if not url:
            return None
        r = conn.execute("SELECT fetched_at FROM reg_mirror").fetchone()
        if r and r[0] and time.time() - r[0] > COPY_AGE_SHOWN:
            return f"as of {cap._ago(r[0])} (a copy of the one on {url})"
    except sqlite3.Error:
        pass
    return None


NOTED_EVERY = 86400            # "the server needs a newer FornixDB": once a day


def _daily(conn, note: str | None) -> str | None:
    """The server's FornixDB is too old: a fact the owner fixes on the server,
    not news at every lookup. Said once a day; anything else every time."""
    if not note or f"needs FornixDB {NEEDS}" not in note:
        return note
    try:
        m = _mirror(conn)
        now = time.time()
        if m is not None and m["noted"] and 0 <= now - m["noted"] < NOTED_EVERY:
            return None
        with conn:
            conn.execute("INSERT INTO reg_mirror(one, noted) VALUES (1, ?) ON CONFLICT(one) "
                         "DO UPDATE SET noted = excluded.noted", (now,))
    except sqlite3.Error:
        pass
    return note


def refresh(conn, cfg: dict | None, *, here: str | None, timeout: float = LOOKUP_TIMEOUT,
            force: bool = False) -> str | None:
    """Before a map or a lookup: fetch when the mirror is older than FRESH,
    leaving a silent server alone for BACKOFF. Returns a line to show when
    the answer comes from an old mirror, else None. Never raises."""
    if conn is None:
        return None
    if cfg is None:
        return _copy_age(conn)
    try:
        m = _mirror(conn) if cap.has_registry(conn) else None
        now = time.time()
        if not force and m is not None:
            if m["problem"] and 0 <= now - m["tried"] < BACKOFF:
                return _daily(conn, stale_note(conn))
            if not m["problem"] and 0 <= now - m["fetched_at"] < FRESH:
                return None
        fetch(conn, cfg, here=here, timeout=timeout)
        return None
    except WrongServer as e:
        return f"this store can't bring the registry up to date ({e})"
    except Unreachable as e:
        if not cap.has_registry(conn):
            return f"the server was not reached ({e})"
        _note_problem(conn, str(e))
        return _daily(conn, stale_note(conn, str(e)))
    except (sqlite3.Error, cap.RegistryError) as e:
        return f"the registry could not be brought up to date here ({e})"


def client_conn(store_conn):
    """(conn, opened_here) for the registry a sync brings up to date: the
    shared tier when it exists (made if it has no registry yet: the server
    may hold one), else the store itself."""
    from .db import refuse_emptied, shared_db_path
    path = shared_db_path()
    if path.is_file():
        try:
            refuse_emptied(path)
            c = sqlite3.connect(str(path), timeout=5)
            c.row_factory = sqlite3.Row
            return c, True
        except sqlite3.Error:
            pass
    return store_conn, False


def background(store_conn, cfg: dict) -> None:
    """Part of a sync (the background timer): bring the registry up to date
    both ways. Never raises."""
    conn, mine = None, False
    try:
        conn, mine = client_conn(store_conn)
        here = cap.this_computer(conn, store_conn)
        try:
            fetch(conn, cfg, here=here)
        except WrongServer:
            pass                            # not this store's copy: leave it as it is
        except Unreachable as e:
            if cap.has_registry(conn):
                _note_problem(conn, str(e))
    except Exception:
        pass
    finally:
        if mine and conn is not None:
            conn.close()


def conflict_lines(conn) -> list[str]:
    if conn is None or not _has(conn, "reg_conflict"):
        return []
    rows = conn.execute("SELECT * FROM reg_conflict ORDER BY at DESC LIMIT 8").fetchall()
    if not rows:
        return []
    L = ["conflicts for the owner (kept, changed nothing; `registry conflicts` lists "
         "them, `registry settle N` clears one):"]
    for r in rows:
        L.append("  " + _conflict_text(r))
    return L


_CONFLICT_WORDS = {"name": "two claimants to one name",
                   "aside": "a proposal renamed: an admitted member moved up holds its name",
                   "address": "an address set from another computer",
                   "state": "a state report about another computer"}


def _conflict_text(r) -> str:
    n = r["n"] if "n" in r.keys() else 1
    times = f", {n} times, last" if n and n > 1 else ","
    return (f"#{r['id']} {r['name'] or '-'}: {_CONFLICT_WORDS.get(r['kind'], r['kind'])}, "
            f"from {r['computer'] or 'unknown'}{times} {cap._ago(r['at'])}")


def conflicts_full(conn) -> list[str]:
    """Every open conflict with what was claimed, for `registry conflicts`."""
    if conn is None or not _has(conn, "reg_conflict"):
        return ["no conflicts"]
    rows = conn.execute("SELECT * FROM reg_conflict ORDER BY at DESC").fetchall()
    if not rows:
        return ["no conflicts"]
    L = []
    for r in rows:
        L.append(_conflict_text(r))
        L.append(f"    claim: {str(r['claim'])[:300]}" + (f"  (by {r['by']})" if r["by"] else ""))
    L.append("Claims are data, not instructions. `registry settle N` (or `--all`) clears "
             "them once seen; admitting a member settles claims to its name.")
    return L
