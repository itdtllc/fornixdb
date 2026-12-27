"""Claude Code's own record of its sessions, for the capability registry.

Claude Code keeps one small JSON file per running session in
~/.claude/sessions/ (pid, sessionId, cwd, name, startedAt). From them this
adapter gives the registry two things:

  * the FACTS about where a session is: its computer, its folder and, when it
    has one, its name. Facts are what would still hold after a restart; the
    session ID and the process ID change every time, so they are not facts.
  * the list of sessions still running, so the registry notices a member
    whose session ended without saying so (a closed window, a crash).

Only local files are read; nothing is contacted. Reading the files needs no
process check, so the facts work everywhere. The running list does: a file
whose process is gone is a leftover. On Windows os.kill(pid, 0) would END the
process, so there the check asks the system for the process's exit code
(standard library ctypes) and compares its start time with the session's, as
Windows reuses process ids quickly.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from ..capability import open_registry as registry_conn

REACH = "claude-code"


def sessions_dir() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(base).expanduser() / "sessions"


_STILL_ACTIVE = 259
_QUERY_LIMITED = 0x1000            # PROCESS_QUERY_LIMITED_INFORMATION
_EPOCH_AS_FILETIME = 11644473600   # seconds from 1601 to 1970


def _alive_windows(pid: int, started: float | None = None) -> bool:
    """Is process `pid` running, and is it the one that started at `started`
    (epoch seconds)? Never sends the process anything."""
    try:
        import ctypes
        from ctypes import wintypes
        k = ctypes.windll.kernel32
        # declared, so a HANDLE is never cut to a 32-bit int
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k.GetExitCodeProcess.restype = wintypes.BOOL
        k.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        k.GetProcessTimes.restype = wintypes.BOOL
        k.GetProcessTimes.argtypes = (wintypes.HANDLE,
                                      *(ctypes.POINTER(wintypes.FILETIME),) * 4)
        k.CloseHandle.restype = wintypes.BOOL
        k.CloseHandle.argtypes = (wintypes.HANDLE,)
        h = k.OpenProcess(_QUERY_LIMITED, False, int(pid))
        if not h:
            return False
        try:
            code = wintypes.DWORD()
            if not k.GetExitCodeProcess(h, ctypes.byref(code)) \
                    or code.value != _STILL_ACTIVE:
                return False
            if started:
                ft = [wintypes.FILETIME() for _ in range(4)]
                if k.GetProcessTimes(h, *(ctypes.byref(f) for f in ft)):
                    c = ft[0]
                    born = ((c.dwHighDateTime << 32) | c.dwLowDateTime) / 1e7 \
                        - _EPOCH_AS_FILETIME
                    if born > started + 5:      # a newer process with a reused id
                        return False
            return True
        finally:
            k.CloseHandle(h)
    except Exception:
        return False


def _alive(pid: int, started: float | None = None) -> bool:
    if sys.platform.startswith("win"):
        return _alive_windows(pid, started)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True             # someone else's process: it exists
    except OSError:
        return False
    return True


def _files(folder: Path | None = None) -> list[dict]:
    """Every session file that parses, with no process check."""
    d = folder or sessions_dir()
    if not d.is_dir():
        return []
    out = []
    for f in d.glob("*.json"):
        try:
            s = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(s, dict) and s.get("sessionId"):
            out.append(s)
    return out


def _facts(s: dict) -> dict:
    """What a session file says about where the session is (no computer: the
    caller knows which computer it is on)."""
    f = {}
    if s.get("cwd"):
        f["folder"] = str(s["cwd"])
    if isinstance(s.get("name"), str) and s["name"].strip():
        f["session-name"] = s["name"].strip()
    return f


def session_facts(session_id: str | None, cwd: str | None, computer: str,
                  folder: Path | None = None) -> dict:
    """The facts for one session: its computer, folder and name. The folder
    comes from the session's own file when there is one, the same source the
    running list reads, so the hook and the list never give two answers; the
    hook's cwd is used only when there is no file. (Claude Code's file keeps
    the folder the session was started in; the hook's cwd follows a `cd`.)"""
    f = {"computer": computer}
    if cwd:
        f["folder"] = str(cwd)
    if session_id:
        for s in _files(folder):
            if str(s.get("sessionId")) == str(session_id):
                f.update(_facts(s))
                break
    return f


def named_facts(session_id: str | None, cwd: str | None, computer: str) -> dict:
    """session_facts, and the session name a host that names its own session
    (FORNIXDB_SESSION_ID) gives beside it. For the command and the agent's tools."""
    from ..tasks import own_session_id
    f = session_facts(session_id, cwd, computer)
    name = (os.environ.get("FORNIXDB_SESSION_NAME") or "").strip()
    if name and own_session_id():
        f["session-name"] = name
    return f


def live_sessions(folder: Path | None = None) -> list[dict] | None:
    """[{session_id, facts, reach, started}] for every Claude Code session
    running on this computer, or None when that can't be known here."""
    d = folder or sessions_dir()
    if not d.is_dir():
        return None
    out = []
    for s in _files(d):
        try:
            pid = int(s.get("pid") or 0)
        except (TypeError, ValueError):
            continue
        started = s.get("startedAt")
        at = started / 1000.0 if isinstance(started, (int, float)) else None
        if not pid or not s.get("cwd") or not _alive(pid, at):
            continue
        out.append({"session_id": str(s["sessionId"]), "facts": _facts(s), "reach": REACH,
                    "started": at})
    return out


def on_prompt(store_conn, session_id: str | None, cwd: str | None) -> None:
    """The prompt hook's beat, plus the host's list of running sessions.
    Swallows every error: a registry never breaks or delays a prompt."""
    if not session_id or not cwd:
        return
    conn, mine = registry_conn(store_conn)
    if conn is None:
        return
    try:
        from .. import capability as cap
        comp = cap.this_computer(conn, store_conn)
        cap.beat(conn, session_facts(session_id, cwd, comp), session_id, reach=REACH)
        live = live_sessions()
        if live is not None:
            cap.observe(conn, comp, live, reach=REACH)
    except Exception:
        pass
    finally:
        if mine:
            conn.close()


def on_end(store_conn, session_id: str | None) -> None:
    if not session_id:
        return
    conn, mine = registry_conn(store_conn)
    if conn is None:
        return
    try:
        from .. import capability as cap
        cap.end(conn, session_id)
    except Exception:
        pass
    finally:
        if mine:
            conn.close()


def observe_now(conn, *store_conns) -> None:
    """For the `registry` verb: bring up and down up to date before it answers."""
    try:
        live = live_sessions()
        if live is None:
            return
        from .. import capability as cap
        cap.observe(conn, cap.this_computer(conn, *store_conns), live, reach=REACH)
    except Exception:
        pass
