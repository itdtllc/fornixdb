"""The failure journal: one JSON line per FornixDB failure that a caller would
otherwise never see (`error_log.jsonl`, beside the store).

Every consumer of a memory store has a reason to swallow errors. A host hook
must never make a prompt or a tool call look like it failed; a background
program must never stall on its memory; an MCP call must come back as a tool
result, not a crash. Each of those is right on its own, and together they mean
a broken store, a bug, or a refused write disappears without a trace. Measured
2026-10-14: a background consumer's writes had failed on every repeated name
for over a month, and the only way it surfaced was an analysis pass.

So the failure is recorded HERE, at the point it happens, whoever called — and
`brief` and `doctor` read it back. The journal records what failed and why
(the command verb and the exception), never the memory content being written:
it sits beside the store with the same permissions, but there is no reason for
a gist to be copied into a second file.

Writing to the journal must never be the thing that fails: every function here
swallows its own errors. A store with no file (in-memory) has no journal.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

LOG_NAME = "error_log.jsonl"
# keep the file bounded: when it passes MAX_BYTES, the oldest half is dropped
MAX_BYTES = 256 * 1024
MAX_MESSAGE = 300


def path_for(db_path: str | os.PathLike | None) -> Path | None:
    """The journal beside `db_path` (default: the default store). None for an
    in-memory store, or when the store's directory does not exist — the
    journal never creates directories a store did not."""
    try:
        if db_path is None:
            from .db import default_db_path
            db_path = default_db_path()
        s = str(db_path)
        if not s or s == ":memory:" or s.startswith("file::memory:"):
            return None
        p = Path(s).expanduser()
        return p.with_name(LOG_NAME) if p.parent.is_dir() else None
    except Exception:
        return None


def path_for_store(store) -> Path | None:
    """The journal beside an OPEN store's file (None when in-memory)."""
    try:
        row = store.conn.execute(
            "SELECT file FROM pragma_database_list WHERE name='main'").fetchone()
        return path_for(row[0]) if row and row[0] else None
    except Exception:
        return None


def record(db_path, where: str, exc: BaseException, *,
           path: Path | None = None) -> None:
    """Append one failure. `where` names the entry point and verb, e.g.
    "cli store" or "hook session-end". Never raises."""
    try:
        log = path or path_for(db_path)
        if log is None:
            return
        entry = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "where": where,
            "error": type(exc).__name__,
            "message": " ".join(str(exc).split())[:MAX_MESSAGE],
        }
        _trim(log)
        fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except Exception:
        pass


def _trim(log: Path) -> None:
    try:
        if log.exists() and log.stat().st_size > MAX_BYTES:
            lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
            keep = lines[len(lines) // 2:]
            log.write_text("\n".join(keep) + "\n", encoding="utf-8")
    except Exception:
        pass


def recent(log: Path | None, hours: float = 24) -> list[dict]:
    """Failures in the last `hours`, oldest first. [] when there is no journal
    or it can't be read."""
    if log is None:
        return []
    try:
        if not log.exists():
            return []
        cutoff = (datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds")
        out = []
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            ts = e.get("ts") if isinstance(e, dict) else None
            if isinstance(ts, str) and ts >= cutoff:
                out.append(e)
        return out
    except Exception:
        return []


def summary_line(log: Path | None, hours: float = 24) -> str | None:
    """One line for `brief`, or None when nothing failed."""
    errs = recent(log, hours)
    if not errs:
        return None
    last = errs[-1]
    where = sorted({e.get("where", "?") for e in errs})
    return (f"--- {len(errs)} FornixDB failure{'s' if len(errs) != 1 else ''} in the "
            f"last {hours:g}h ({', '.join(where)}) — last: {last.get('where')}: "
            f"{last.get('error')}: {str(last.get('message', ''))[:90]} "
            f"(`fornixdb errors` lists them) ---")
