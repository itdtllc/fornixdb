"""Back-fill episodic memories from Claude Code session transcripts (JSONL).

OPTIONAL adapter — the fornixdb core has no dependency on Claude Code. This
exists because Claude Code happens to persist full session transcripts at
~/.claude/projects/<project>/<session-id>.jsonl, which is a ready-made raw
episodic archive. We read it (never modify it) and emit one episodic row per
session: time span, project, and an algorithmic gist (Design §12 decision 8:
no model required for the baseline import).

Ingestion is gated to the owner's own words (B2, security assessment #176): a
session row is built ONLY from real user prompts. Tool RESULTS — which Claude
Code records as `tool_result` blocks inside `user`-typed entries, and which
carry fetched web pages, file contents, and command output — are dropped at
this boundary and never enter a gist or detail. Assistant turns are counted,
not quoted.

Usage:
    python3 -m fornixdb.adapters.claude_code_transcripts <projects-dir-or-project> [--db PATH]
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path

from .. import clock
from ..core import NO_REQUEST, MemoryStore
from ..proactive import active_project_from_cwd

MAX_GIST_PROMPT = 140
MAX_GIST_CLOSING = 110    # opening + closing keeps the gist in the 301-400
                          # band core.GIST_MAX_CHARS measured as most-used
MAX_DETAIL_PROMPT = 600
MAX_LISTED_PROMPT = 180   # each entry of the detail's request list
MAX_LISTED = 30           # list at most this many; the middle is elided


def _to_local(ts: str) -> str:
    """UTC transcript timestamp → naive local ISO, so 'yesterday' means the
    owner's yesterday, not UTC's."""
    try:
        return (datetime.fromisoformat(ts.replace("Z", "+00:00"))
                .astimezone(clock.zone()).replace(tzinfo=None, microsecond=0).isoformat())
    except ValueError:
        return ts


def _text_of(content) -> str:
    """Flatten a user-message content field (string or block list) to text.
    Only genuine `text` blocks are kept — tool_result / image / other block
    types are never flattened in (B2: tool payloads stay out of memory)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            b.get("text", "") for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _is_tool_result(content) -> bool:
    """True if a `user`-typed transcript entry is actually a tool RESULT fed
    back to the model (web pages, file contents, command output) rather than
    the owner speaking. These are dropped wholesale at ingestion (B2) so their
    payload can never reach a memory — we key rows off real prompts only."""
    return isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def _is_real_prompt(text: str) -> bool:
    t = text.strip()
    return bool(t) and not t.startswith("<") and not t.startswith("Caveat:")


def _is_harness_entry(d: dict) -> bool:
    """True for `user`-typed entries Claude Code injects itself: image-size
    notes, skill bodies, usage-limit notices, compaction summaries (model
    text), and messages from OTHER sessions or subagents (another model's
    words). Claude Code flags every one of them; none is the owner speaking,
    so like tool results they never reach a row (B2). Measured 2026-10-19 over
    every local transcript: the flags caught all 476 such entries and no
    prompt the owner typed."""
    if d.get("isMeta") or d.get("isCompactSummary"):
        return True
    origin = d.get("origin")
    return isinstance(origin, dict) and origin.get("kind") not in (None, "human")


def _peer_name(d: dict) -> str | None:
    """The sender's session name for a peer message — a label, never its text."""
    origin = d.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") != "peer":
        return None
    name = re.sub(r"[^\w.-]", "", str(origin.get("name") or ""))[:40]
    return name or "another session"


# "save what is necessary so I can exit" closes most sessions. It says nothing
# about the session, so the closing line shown is the last request before it.
_SIGN_OFF = re.compile(r"\b(exit|quit|log ?off|sign ?off|go to (sleep|bed)|"
                       r"wrap (it )?up|call it a (day|night))\b", re.I)
_SAVE = re.compile(r"\b(save|store|record|remember)", re.I)


def _is_sign_off(text: str) -> bool:
    return (len(text) <= 240 and bool(_SIGN_OFF.search(text))
            and bool(_SAVE.search(text)))


# A restart tool opens the new session with a tagged line that points at a
# handoff file. The tool typed it, not the owner, and it is the same every time.
_RESTART = re.compile(r"\[[^\]\n]{2,40}\] .{0,60}\b(?:previous|earlier|last) session\b",
                      re.I)
_HANDOFF_FILE = re.compile(r"[\w.-]*handoff[\w.-]*\.(?:md|txt)\b", re.I)


def _handoff_of(text: str) -> str | None:
    """The handoff file's name when `text` is a restart tool's opening line."""
    if not _RESTART.match(text):
        return None
    m = _HANDOFF_FILE.search(text)
    return m.group(0) if m else None


def _is_substantive(text: str) -> bool:
    return len(text.split()) >= 3 and not _is_sign_off(text)


def _clip(text: str, n: int) -> str:
    """Cut at a word boundary, marked, so a line never ends mid-word."""
    if len(text) <= n:
        return text
    cut = text.rfind(" ", 0, n)
    return text[:cut if cut > n // 2 else n].rstrip(" ,;:") + "…"


def summarize_session(path: Path) -> dict | None:
    """One pass over a transcript: time span, branch, counts, the owner's
    prompts (first, last, last substantive, all), and who opened it if another
    session did."""
    session_id = path.stem
    first_ts = last_ts = None
    branch = cwd = None
    user_prompts: list[str] = []
    opened_by = handoff = None
    assistant_turns = 0

    with path.open(encoding="utf-8") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = d.get("timestamp")
            if ts:
                first_ts = first_ts or ts
                last_ts = ts
            if d.get("type") == "user" and not d.get("isSidechain"):
                content = (d.get("message") or {}).get("content")
                if _is_tool_result(content):
                    continue  # tool payload, not a prompt — never ingested (B2)
                branch = d.get("gitBranch") or branch
                cwd = d.get("cwd") or cwd
                if _is_harness_entry(d):
                    if not (user_prompts or opened_by or handoff):
                        opened_by = _peer_name(d)
                    continue  # not the owner's words — never ingested (B2)
                text = _text_of(content)
                if not user_prompts and handoff is None:
                    handoff = _handoff_of(text.strip())
                    if handoff:
                        continue
                if _is_real_prompt(text):
                    user_prompts.append(" ".join(text.split()))
            elif d.get("type") == "assistant" and not d.get("isSidechain"):
                assistant_turns += 1

    if not first_ts or not (user_prompts or opened_by or handoff):
        return None  # empty / non-conversation file
    closing = next((p for p in reversed(user_prompts[1:]) if _is_substantive(p)),
                   None)
    return {
        "session_id": session_id,
        "started": _to_local(first_ts),
        "ended": _to_local(last_ts or first_ts),
        "branch": branch,
        "cwd": cwd,
        "user_turns": len(user_prompts),
        "assistant_turns": assistant_turns,
        "first_prompt": user_prompts[0] if user_prompts else "",
        "last_prompt": user_prompts[-1] if user_prompts else "",
        "closing_prompt": closing,
        "prompts": user_prompts,
        "opened_by": opened_by,
        "handoff": handoff,
    }


def compose_session(s: dict, path: Path, fallback_dir=None) -> tuple[str, str]:
    """The gist and detail for one summarized session. Shared by the back-fill
    and the SessionEnd hook so the two can never drift apart."""
    head = (f"Session {s['started'][:10]} ({s['user_turns']} user turns"
            + (f", branch {s['branch']}" if s["branch"] else "")
            + (f", opened by a message from {s['opened_by']}"
               if s["opened_by"] else "")
            + (f", continued from {s['handoff']}" if s["handoff"] else "") + ")")
    if s["first_prompt"]:
        gist = f"{head}: {_clip(s['first_prompt'], MAX_GIST_PROMPT)}"
    else:
        gist = f"{head}: {NO_REQUEST}"
    if s["closing_prompt"]:
        gist += f" — last ask: {_clip(s['closing_prompt'], MAX_GIST_CLOSING)}"

    parts = [
        f"Claude Code session {s['session_id']}\n"
        f"Project dir: {s['cwd'] or fallback_dir or path.parent}\n"
        f"Span: {s['started']} → {s['ended']}\n"
        f"Turns: {s['user_turns']} user / {s['assistant_turns']} assistant"]
    if s["opened_by"]:
        parts.append(f"Opened by a message from {s['opened_by']} "
                     "(another session's words; not stored).")
    if s["handoff"]:
        parts.append(f"Continued from a handoff file: {s['handoff']}")
    if s["first_prompt"]:
        parts.append(f"Opening request:\n{s['first_prompt'][:MAX_DETAIL_PROMPT]}")
    if s["closing_prompt"]:
        parts.append(f"Last substantive request:\n"
                     f"{s['closing_prompt'][:MAX_DETAIL_PROMPT]}")
    if s["last_prompt"] and s["last_prompt"] not in (s["first_prompt"],
                                                     s["closing_prompt"]):
        parts.append(f"Closing request:\n{s['last_prompt'][:MAX_DETAIL_PROMPT]}")
    prompts = s["prompts"]
    if len(prompts) > 2:
        shown = [_clip(p, MAX_LISTED_PROMPT) for p in prompts]
        if len(shown) > MAX_LISTED:
            half = MAX_LISTED // 2
            shown = (shown[:half] + [f"… {len(shown) - 2 * half} more …"]
                     + shown[-half:])
        parts.append(f"Owner requests in order ({len(prompts)}):\n"
                     + "\n".join(f"- {p}" for p in shown))
    parts.append(f"Full transcript: {path}")
    return gist, "\n\n".join(parts)


def import_project_dir(store: MemoryStore, project_dir: str | Path) -> dict:
    """Import every session transcript in one ~/.claude/projects/<project> dir."""
    project_dir = Path(project_dir).expanduser()
    # Fallback only: the ~/.claude/projects/<dir> name encodes the session's
    # LAUNCH cwd, which is wrong when the session cd'd into another project.
    # Prefer each session's own recorded cwd (below); fall back to this.
    dir_project = project_dir.name.split("-")[-1] or project_dir.name
    imported = skipped = 0

    for path in sorted(project_dir.glob("*.jsonl")):
        session_id = path.stem
        if store.conn.execute(
            "SELECT 1 FROM memory WHERE session_id = ? AND source = 'claude-code-transcript'",
            (session_id,),
        ).fetchone():
            skipped += 1
            continue
        s = summarize_session(path)
        if s is None:
            skipped += 1
            continue
        # Derive project from the session's actual working dir, not the launch
        # dir baked into project_dir's name.
        project = active_project_from_cwd(s["cwd"]) or dir_project
        gist, detail = compose_session(s, path, project_dir)
        store.store(
            gist, detail,
            kind="episodic",
            project=project,
            event_time=s["started"],
            event_time_end=s["ended"],
            session_id=session_id,
            salience=0.4,  # raw sessions start below hand-stored memories
            source="claude-code-transcript",
            source_ref=str(path),
        )
        store.record_session(session_id, project=project, started=s["started"],
                             ended=s["ended"], source="claude-code",
                             source_ref=str(path))
        imported += 1

    return {"project": dir_project, "imported": imported, "skipped": skipped}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("path", help="a ~/.claude/projects/<project> dir, or the "
                                 "projects root to import all of them")
    ap.add_argument("--db")
    args = ap.parse_args(argv)
    store = MemoryStore(db_path=args.db)
    root = Path(args.path).expanduser()

    dirs = [root]
    if not list(root.glob("*.jsonl")):  # projects root → recurse one level
        dirs = [d for d in sorted(root.iterdir()) if d.is_dir() and list(d.glob("*.jsonl"))]

    total = 0
    for d in dirs:
        r = import_project_dir(store, d)
        total += r["imported"]
        print(f"{r['project']}: imported {r['imported']}, skipped {r['skipped']}")
    print(f"total imported: {total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
