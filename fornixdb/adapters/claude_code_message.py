"""Claude Code PostToolUse hook for SendMessage: how to keep a record of a
member's help, said at the moment an agent asks for it.

An agent that asks another session for help does it with the host's own
message tool, where FornixDB is not in sight; a hint printed anywhere else is
missed. So once a message to an ADMITTED member of the capability registry has
gone out, this hook adds one line beside the tool's result: the command that
records how it went. Once a session a day without an open goal, and once for
each new member of an open one.

It is not recall: it shows no memory and reads no operating level. It obeys the
switches the `registry map` pointer obeys: `ingest_mode=explicit` and `config
registry_pointer off`. It records nothing in the registry (a message is not yet
a part in anything), sends nothing, starts nothing, and never holds up or fails
the message.

It is silent for a reply (a raw address, or a member that wrote first), inside
a turn another session's message started (that session is the one arranging),
in a subagent, and for anyone who is not exactly one admitted member.

A settings file that already runs claude_code_cadence for every tool needs
nothing more: that hook calls this one. Otherwise:

    {"hooks": {"PostToolUse": [{"matcher": "SendMessage", "hooks": [{"type": "command",
        "timeout": 5, "command": "/path/.venv/bin/python -m
        fornixdb.adapters.claude_code_message --db /path/store/fornix.db"}]}]}}
"""

from __future__ import annotations

import argparse
import json
import re
import sys

TOOL = "SendMessage"
TAIL_BYTES = 262_144
KEY = "goal_note_"              # + session_id, in the store's meta
_REF = re.compile(r"\s*\[[0-9A-Fa-f]+\]$")
_OFF = ("off", "0", "false")


def receiver(payload: dict) -> str | None:
    """The name a message really went to, or None: another tool, a subagent's
    call, a send that failed, no text, or an address instead of a name (that is
    how a session answers one that wrote to it)."""
    if payload.get("tool_name") != TOOL or payload.get("agent_id") \
            or (payload.get("hook_event_name") or "PostToolUse") != "PostToolUse":
        return None
    said, asked = payload.get("tool_response"), payload.get("tool_input")
    if isinstance(said, str):
        try:
            said = json.loads(said)
        except ValueError:
            return None
    if not isinstance(said, dict) or said.get("success") is not True \
            or not isinstance(asked, dict) or not str(asked.get("message") or "").strip():
        return None
    to = _REF.sub("", str(asked.get("to") or "").strip())
    return None if not to or ":" in to or to.lower() == "main" else to


def _tail(path) -> list[str]:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - TAIL_BYTES))
            return f.read().decode("utf-8", "replace").splitlines()
    except (OSError, TypeError, ValueError):
        return []


def _came_in(d: dict) -> bool:
    """Is this line a message that arrived, at a turn's start or within it? Not
    a tool's output that quotes one (an old log, another session's transcript)."""
    if d.get("type") == "attachment":
        return (d.get("attachment") or {}).get("type") == "queued_command"
    said = (d.get("message") or {}).get("content")
    return d.get("type") == "user" and not (isinstance(said, list) and any(
        isinstance(c, dict) and c.get("type") == "tool_result" for c in said))


def answering(transcript, names) -> bool:
    """Is this message part of someone else's request, or a reply? True when
    another session's message began this turn, or one of `names` wrote here
    lately. The transcript's format is the host's own and may change: what
    can't be read counts as no."""
    names = {n.lower() for n in names}
    marks = [f'from-name=\\"{n}\\"' for n in names]
    began = None                        # who began the turn: the newest line that says
    for ln in reversed(_tail(transcript)):
        low = ln.lower()
        wrote = any(m in low for m in marks)
        if not wrote and ('"user"' not in ln or began is not None):
            continue
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if wrote and _came_in(d):
            return True
        if d.get("type") != "user" or began is not None:
            continue
        origin = d.get("origin") if isinstance(d.get("origin"), dict) else {}
        kind = origin.get("kind") or d.get("turnOrigin")
        # a finished task or a subagent's report comes in the middle of a turn
        if kind and "task" not in str(kind) and not origin.get("senderTaskId"):
            if kind == "peer":
                return True
            began = kind
    return False


def _member(cap, conn, to: str) -> dict | None:
    """The one admitted member a receiver's name means: its own name, a former
    one, or the name of a session on this computer that is a member now."""
    try:
        pid = cap._pid(conn, to)
    except cap.RegistryError:
        return None
    if pid is None:
        from .claude_code_sessions import _files
        sids = {str(s["sessionId"]) for s in _files()
                if str(s.get("name") or "").strip().lower() == to.lower()}
        pids = {r[0] for sid in sids for r in conn.execute(
            "SELECT provider_id FROM reg_state WHERE session_id = ? AND ended_at IS NULL",
            (sid,))}
        if len(pids) != 1:
            return None
        pid = pids.pop()
    r = conn.execute("SELECT name, uid FROM reg_provider WHERE id = ? AND status = 'confirmed'",
                     (pid,)).fetchone()
    return {"name": r[0], "uid": r[1]} if r else None


def _say_once(store, conn, session_id: str, member: dict, who: dict, now) -> str | None:
    """The line, with the fact that it was said kept in the same transaction:
    two hooks at once give one line. A lock not had soon raises."""
    from .. import registry_goal as rg
    from ..capability import HOOK_BUSY_MS
    from ..proactive import WRITE_CMD
    sc, key = store.conn, KEY + session_id
    cmd = WRITE_CMD.get() or f"{sys.executable} -m fornixdb --db {store._db_path}"
    sc.execute(f"PRAGMA busy_timeout = {HOOK_BUSY_MS}")
    if sc.in_transaction:
        sc.commit()
    sc.execute("BEGIN IMMEDIATE")
    try:
        r = sc.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        try:
            said = json.loads(r[0]) if r else {}
        except ValueError:
            said = {}
        line = rg.note_for(conn, member, cmd, said, now=now, **who)
        if line:
            sc.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                       (key, json.dumps(said)))
        sc.commit()
        return line
    except BaseException:
        sc.rollback()
        raise


def note(payload: dict, db_path=None, now: float | None = None) -> str | None:
    """The line to put beside the tool's result, or None. Never raises: what
    goes wrong is one row in the error log."""
    try:
        to, sid = receiver(payload), payload.get("session_id")
        if not to or not sid:
            return None
        from ..remote import remote_config
        if remote_config() is not None:     # its memory and registry are elsewhere
            return None
        from .. import capability as cap
        from ..core import MemoryStore
        from ..multistore import get_config
        from .native_memory import auto_background_enabled
        with MemoryStore(db_path=db_path) as store:
            if not auto_background_enabled(store) or store.frozen() \
                    or (get_config(store, "registry_pointer", "on") or "on") in _OFF:
                return None
            conn, mine = cap.open_registry(store.conn)
            if conn is None:
                return None
            try:
                member = _member(cap, conn, to)
                if member is None or answering(payload.get("transcript_path"),
                                               {to, member["name"]}):
                    return None
                from ..cli import session_member, session_writer
                here = cap.this_computer(conn, store.conn)
                me = session_member(cap, conn, here, sid, payload.get("cwd"))
                if me and me["uid"] == member["uid"]:
                    return None
                return _say_once(store, conn, str(sid), member,
                                 {"by": session_writer(store, sid), "here": here,
                                  "by_uid": me["uid"] if me else None}, now)
            finally:
                if mine:
                    conn.close()
    except Exception as e:
        from .. import errlog
        errlog.record(db_path, "hook message note", e)
        return None


def main(argv=None) -> int:
    for _stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", help="store path (default: $FORNIXDB_DB or default)")
    args = ap.parse_args(argv)
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    line = note(payload, args.db) if isinstance(payload, dict) else None
    if line:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                                 "additionalContext": line}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
