"""Claude Code UserPromptSubmit hook — proactive relevance-triggered recall (§15.2 #3).

The PULL gap: today recall is opt-in — the AI must think to call `recall_memory`,
and `startup_context` fires only once, at session start. The most common memory
failure is therefore not bad retrieval but NEVER-TRIGGERED retrieval: as a
conversation drifts to a new topic mid-session, nothing re-surfaces unless the
model remembers to ask. This hook makes recall ambient: on each user turn it
runs a relevance-gated recall against the prompt and, when something genuinely
relevant turns up, emits a small provenance-tagged "possibly-relevant past"
block into the model's context — no tool call needed.

ADDITIVE, never a takeover (the #2 / #276 principle): this only ADDS a block; it
never replaces, intercepts, or owns the host's native memory injection. Delete
FornixDB and Claude Code's own memory is untouched.

Silence is the default. Nothing is injected unless a hit clears the relevance
floor — and unsolicited PUSH gates HIGHER than an explicit pull (PROACTIVE_RECALL_COS,
not the looser recall_memory include floor), with keyword-only anchors trusted
only in a vectors-off store. Unsolicited noise erodes trust faster than a missed
recall, so an empty turn is the common case.
Cost stays lean (top-K + a char budget) because the measured price of memory is
the PREFILL of what it adds to the prompt, not the recall itself.

Respects the same switches as the other background automation:
  - ingest_mode=explicit  → off entirely (the "leave my background alone" switch)
  - `proactive_recall` → off by default since 1.7.0 (`level L3` turns it on);
    when off, the hook still delivers due reminders and the once-per-session
    write-back hint (naming the capture mode), and nothing else
  - cross-turn dedup: a memory already injected this session is not re-injected

Wire it in Claude Code settings.json (stdout of a UserPromptSubmit hook is added
to the model's context):

    {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command":
        "/path/.venv/bin/python -m fornixdb.adapters.claude_code_recall --db /path/store/fornix.db"}]}]}}

Always exits 0 — proactive recall must never make submitting a prompt look like
an error, and a silent turn (no relevant memory) is success, not failure.
"""

from __future__ import annotations

import argparse
import json
import sys

from ..core import MemoryStore
# The L4 cadence adapter owns the per-session turn counter; the L3 hook only
# advances it (one-directional, constant-light import — no heavy deps run).
from .claude_code_cadence import bump_turn as _bump_turn
# The relevance gate, block formatter, and per-turn orchestration are
# host-neutral and live in the core (`fornixdb.proactive`) so the L4 cadence
# controller can reuse them without depending on this Claude-Code adapter
# (#276/#332). Re-exported here for back-compat with existing imports.
from ..proactive import (  # noqa: F401
    HEADER,
    _format_block,
    active_project_from_cwd,
    format_block,
    proactive_recall,
    relevant_memories,
)


def recall_block(store: MemoryStore, prompt: str, session_id: str | None,
                 project: str | None, *, here: bool = False,
                 said: str | None = None, reminders: bool = True) -> str:
    """The store side of the hook (run locally, or by a FornixDB server for a
    machine whose memory lives there). `reminders` False: this login may not
    take or confirm the owner's reminders, so they are left alone."""
    # Bump the per-session turn counter the L4 cadence adapter reads to scope
    # its episode (pulse budget + dedup) to one user turn. Cheap and
    # best-effort: if L4 isn't wired this is just an unused config row, and a
    # read-only store simply skips it.
    if session_id:
        _bump_turn(store, session_id)
    block = proactive_recall(store, prompt, session_id=session_id,
                             active_project=project, reminders=reminders) or ""
    tasks = _tasks_block(store, session_id, project, here, (said, prompt))
    return "\n\n".join(b for b in (block, tasks) if b)


def _tasks_block(store: MemoryStore, session_id: str | None, project: str | None,
                 here: bool, texts) -> str | None:
    """Shared tasks: this project's open ones when a session starts, then only
    what other sessions changed, and any step that `texts` (the session's last
    answer, the new prompt) say is finished but nobody marked. Trouble here never costs the prompt its memory."""
    from .native_memory import auto_background_enabled
    try:
        if not session_id or not auto_background_enabled(store):
            return None
        from ..proactive import resolve_active_project
        from ..tasks import session_block, spoken_hint
        active = resolve_active_project(store, project, session_id=session_id)
        parts = (session_block(store, session_id, active, here=here),
                 spoken_hint(store, session_id, texts, active, here=here))
        return "\n".join(p for p in parts if p) or None
    except Exception as e:
        from .. import errlog
        errlog.record(store._db_path, "hook shared tasks", e)
        return None


def last_answer(transcript) -> str | None:
    """The text of the session's last answer, from the end of its transcript."""
    try:
        with open(transcript, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 262_144))
            lines = f.read().decode("utf-8", "replace").splitlines()
        for ln in reversed(lines):
            try:
                d = json.loads(ln)
                if d.get("type") != "assistant":
                    continue
                parts = d["message"]["content"]
                text = "\n".join(c["text"] for c in parts if c.get("type") == "text")
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if text.strip():
                return text[:6000]
    except (OSError, TypeError):
        pass
    return None


def main(argv=None) -> int:
    # Claude Code reads this hook's stdout as UTF-8 and writes the hook JSON as
    # UTF-8, but Python's piped stdio defaults to the OS code page on Windows
    # (cp1252) — so the header's `·`/`—` and any non-ASCII gist would round-trip
    # as `�`. Force UTF-8 on stdin/stdout — and stderr, whose diagnostics carry
    # `—` that would otherwise mojibake — so nothing the hook emits is corrupted.
    for _stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", help="store path (default: $FORNIXDB_DB or default)")
    ap.add_argument("--prompt", help="prompt text (otherwise read from the hook "
                                     "JSON on stdin)")
    args = ap.parse_args(argv)

    prompt, session_id, cwd, said = args.prompt, None, None, None
    if prompt is None:
        try:
            payload = json.loads(sys.stdin.read() or "{}")
            if not isinstance(payload, dict):
                payload = {}
            prompt = payload.get("prompt") or ""
            session_id = payload.get("session_id")
            cwd = payload.get("cwd")
            said = last_answer(payload.get("transcript_path"))
        except json.JSONDecodeError:
            prompt = ""
    if not prompt:
        return 0  # nothing to recall on — silent success

    try:
        project = active_project_from_cwd(cwd)
        from ..remote import RemoteError, remote_config
        rc = remote_config()
        if rc is not None:      # this machine's memory lives on a server
            try:
                block = rc.hook("/hook/recall", {"prompt": prompt, "session_id": session_id,
                                                 "write_cmd": f"{sys.executable} -m fornixdb",
                                                 "said": said,
                                                 "project": project}, timeout=8).get("block")
            except RemoteError as e:   # offline: add nothing, journal nothing
                print(f"fornixdb proactive-recall: {e}", file=sys.stderr)
                block = None
        else:
            with MemoryStore(db_path=args.db) as store:
                block = recall_block(store, prompt, session_id, project, said=said)
                if block:       # out first: a reminder in it is already marked as said
                    print(block, flush=True)
                    block = None
                # capability registry: this session is running here (a no-op
                # when this computer has no registry; never raises)
                from .claude_code_sessions import on_prompt
                on_prompt(store.conn, session_id, cwd)
                # local-first sync (opt-in): fetch other machines' memories now
                # and then, in the background — this prompt never waits on it
                from ..sync import maybe_background
                maybe_background(args.db, store.conn)
        if block:
            # stdout of a UserPromptSubmit hook is added to the model's
            # context (the additive injection seam)
            print(block)
    except Exception as e:  # never make submitting a prompt look like an error
        print(f"fornixdb proactive-recall: error: {e}", file=sys.stderr)
        from .. import errlog   # ...but never let it vanish either
        errlog.record(args.db, "hook proactive-recall", e)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
