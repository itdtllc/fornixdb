"""The large-answer guard: an answer that goes into an AI agent's context stays
under LIMIT characters, unless the caller says why it needs more.

A model reads every character it is handed, and pays for it in context. An
answer of a million characters is a quarter of a million tokens, almost never
what was meant: most often it is a query asked too broadly (every edition of
every status note, say, when only the newest was wanted). So an agent that asks
for more than LIMIT gets a refusal that says how large the answer was and how
to narrow it, and can pass `--large "why"` (over MCP, the `large` argument any
tool takes) when it really needs the whole thing.

A program that reads the answer itself, with no model, is never refused: the
owner's rule is that doing it in a script is fine. Which one is asking is told
by the environment, the way a host marks its tool shells:

  FORNIXDB_CALLER=agent|script   wins when set (hosts, tests, and scripts that
                                 may be run by hand from inside an agent)
  AI_AGENT or CLAUDECODE         set by an agent host: an agent
  FORNIXDB_SESSION_ID            the same, from a host that names its session
  neither                        a person at a terminal, or a program

Only reads are refused (READ_VERBS on the command line; over MCP every tool
but the ones that write). Every other command's answer is counted and, over
LIMIT, noted as sent, so the log shows what else grows large.

This is a guard against accidents, not a lock: an agent that hides the
variables is not stopped. Every answer over LIMIT, sent or refused, is noted
in large_answers.jsonl beside the store (who, what, how large, the reason;
never the answer itself), and `brief` says when there were any.

Writing the log must never be the thing that fails: every function here
swallows its own errors.
"""

from __future__ import annotations

import errno
import io
import json
import os
from datetime import datetime, timedelta
from pathlib import Path

LIMIT = 50_000                  # characters (owner, 2026-12-20)
EXIT = 3                        # the CLI's exit code for a refused (or cut) answer
LOG_NAME = "large_answers.jsonl"
MAX_BYTES = 256 * 1024
MAX_REASON = 200

# verbs whose answer is read, and written by nothing: a refusal after the
# answer was built must not lose anything (`due` marks reminders delivered,
# so it is not here)
READ_VERBS = frozenset({"recall", "timeline", "show", "lineage", "brief", "topics",
                        "stats", "projects", "secrets-scan", "errors", "task", "registry"})
REGISTRY_WRITES = frozenset({"add", "set", "address", "seen", "record", "admit", "confirm",
                             "decline", "retire", "rename", "capability", "settle",
                             "remove-rule", "goal"})
TASK_READS = frozenset({"list", "show"})
# long-running commands: their output over a lifetime is not one answer
NOT_COUNTED = frozenset({"serve", "server", "watch", "feel"})
# MCP tools that write: an answer over LIMIT is noted, never refused, so a
# refusal can't hide what the call already did
MCP_WRITES = frozenset({"remember", "remind_me", "remember_many", "jot", "forget_memory",
                        "mark_irrelevant", "mark_helpful", "shrink_memory", "startup_context",
                        "update_task", "update_provider", "dream", "supersede", "link",
                        "import_markdown", "export_markdown", "look", "feel", "see",
                        "recaption"})


def caller(env=None) -> str:
    """'agent' or 'script', from the environment (see the module text)."""
    env = os.environ if env is None else env
    v = str(env.get("FORNIXDB_CALLER") or "").strip().lower()
    if v in ("agent", "script"):
        return v
    return "agent" if (env.get("AI_AGENT") or env.get("CLAUDECODE")
                       or env.get("FORNIXDB_SESSION_ID")) else "script"


def who(env=None) -> str:
    """Who is asking, for the log: the agent host and its session, or 'script'."""
    env = os.environ if env is None else env
    host = str(env.get("AI_AGENT") or ("claude-code" if env.get("CLAUDECODE") else ""))
    sid = str(env.get("FORNIXDB_SESSION_ID") or env.get("CLAUDE_CODE_SESSION_ID") or "")[:8]
    base = Path(os.getcwd()).name if hasattr(os, "getcwd") else ""
    parts = [p for p in (host.split("_")[0], f"session {sid}" if sid else "",
                         f"in {base}" if base else "") if p]
    return " ".join(parts) or "an agent"


def split(argv: list) -> tuple[str | None, list]:
    """The verb of a command line and the words after it (global options
    before the verb skipped)."""
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--db":
            i += 2
            continue                        # (--db=PATH is one word, skipped below)
        if a.startswith("-"):
            i += 1
            continue
        return a, argv[i + 1:]
    return None, []


def db_in(argv: list) -> str | None:
    """The store a command line names with --db PATH or --db=PATH, if any."""
    for i, a in enumerate(argv):
        if a == "--db" and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith("--db="):
            return a[len("--db="):]
    return None


def counted(verb: str | None) -> bool:
    """Is this a command whose answer is counted (noted over LIMIT, never refused)?"""
    return verb is not None and verb not in NOT_COUNTED


def guarded(verb: str | None, rest: list) -> bool:
    """Is this a read whose whole answer goes to the caller?"""
    if verb not in READ_VERBS:
        return False
    words = [w for w in rest if not w.startswith("-")]
    if verb == "projects":
        return "--apply" not in rest
    if verb == "registry":
        if words[:1] == ["goal"]:
            from .registry_goal import is_handle
            return len(words) == 1 or (len(words) == 2 and is_handle(words[1]))
        return not (words and words[0] in REGISTRY_WRITES)
    if verb == "task":
        return not words or words[0] in TASK_READS
    return True


def reason_in(argv: list) -> str | None:
    """The `--large WHY` reason, if the command line gives one."""
    for i, a in enumerate(argv):
        if a == "--large" and i + 1 < len(argv):
            return " ".join(argv[i + 1].split())[:MAX_REASON] or None
        if a.startswith("--large="):
            return " ".join(a[len("--large="):].split())[:MAX_REASON] or None
    return None


def drop_large(argv: list) -> list:
    """The command line without `--large WHY`: an older server would refuse it,
    and the guard is this computer's, not the server's."""
    out, i = [], 0
    while i < len(argv):
        if argv[i] == "--large":
            i += 2
            continue
        if argv[i].startswith("--large="):
            i += 1
            continue
        out.append(argv[i])
        i += 1
    return out


ADVICE = {
    "timeline": "--current (only the newest edition of each note), a later --since, "
                "a smaller --limit, or a --topic",
    "recall": "a smaller --limit or a narrower query (without --json the answer "
              "keeps to --max-chars)",
    "show": "read the gist with recall first; `show` prints one memory's whole detail",
    "lineage": "a smaller --depth",
    "registry": "`registry show NAME` for one member, or `registry \"NEED\"` to look one up",
    "brief": "recall or timeline for the part you need",
    "recall_memory": "a smaller max_chars or limit",
    "recall_timeline": "a smaller max_chars, or a narrower time phrase",
    "show_memory": "read the gist with recall_memory first",
    "list_memories": "a narrower filter",
}


def refusal(chars: int, verb: str, *, mcp: bool = False) -> str:
    how = ADVICE.get(verb, "a narrower request")
    large = ("pass `large` with the reason" if mcp
             else 'add --large "why" (any reason you can state)')
    script = "" if mcp else (" A program that reads the answer itself, with no model, "
                             "can run with FORNIXDB_CALLER=script.")
    return (f"fornixdb: not sent: the answer is {chars:,} characters (about "
            f"{chars // 4:,} tokens), and answers to an AI agent stop at {LIMIT:,}. "
            f"Narrow it: {how}. If you really need all of it, {large}.{script}")


def reader_gone(e: BaseException) -> bool:
    """Did whoever read our output close it (`... | head -1`)? Windows says
    that with EINVAL."""
    return isinstance(e, BrokenPipeError) or (
        os.name == "nt" and isinstance(e, OSError) and e.errno == errno.EINVAL)


class Counter(io.TextIOBase):
    """Passes writes through to `real` and counts them: a script's answer is
    never held back, and anything interactive (isatty, input prompts) works
    as before. When the reader has gone, the rest is dropped and the command
    finishes its work: what it did is no failure for want of a listener."""

    def __init__(self, real):
        self.real, self.n, self.gone = real, 0, False

    def _try(self, do) -> None:
        if self.gone:
            return
        try:
            do()
        except OSError as e:
            if not reader_gone(e):
                raise
            self.gone = True
            try:        # what is still buffered must not fail again at exit
                null = os.open(os.devnull, os.O_WRONLY)
                os.dup2(null, self.real.fileno())
                os.close(null)
            except (OSError, ValueError, AttributeError):
                pass

    def write(self, s: str) -> int:
        self.n += len(s)
        self._try(lambda: self.real.write(s))
        return len(s)

    def flush(self) -> None:
        self._try(self.real.flush)

    def isatty(self) -> bool:
        return self.real.isatty()

    # io.TextIOBase defines these itself, so __getattr__ would never see them
    @property
    def encoding(self):
        return getattr(self.real, "encoding", None)

    @property
    def errors(self):
        return getattr(self.real, "errors", None)

    def fileno(self) -> int:
        return self.real.fileno()

    def writable(self) -> bool:
        return True

    def __getattr__(self, name):            # encoding, fileno, buffer, reconfigure…
        return getattr(self.real, name)


# ------------------------------------------------------------------ the log

def path_for(db_path) -> Path | None:
    from .errlog import path_for as err_path
    p = err_path(db_path)
    return p.with_name(LOG_NAME) if p else None


def record(db_path, *, where: str, chars: int, sent: bool, caller_kind: str,
           reason: str | None = None, by: str | None = None,
           path: Path | None = None) -> None:
    """Note one answer over LIMIT. Never the answer itself. Never raises."""
    try:
        log = path or path_for(db_path)
        if log is None:
            return
        entry = {"ts": datetime.now().isoformat(timespec="seconds"), "where": where,
                 "caller": caller_kind, "by": (by or "")[:MAX_REASON], "chars": chars,
                 "sent": sent, "reason": (reason or "")[:MAX_REASON]}
        if log.exists() and log.stat().st_size > MAX_BYTES:
            log.write_text("\n".join(_trimmed(log)) + "\n", encoding="utf-8")
        fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except Exception:
        pass


def _trimmed(log: Path) -> list[str]:
    """The log at about half its size. Answers to agents are the ones worth
    reading, so the oldest answers to scripts go first; agent records go only
    when nothing else is left to drop."""
    lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    keep_from = len(lines) // 2
    out = []
    for i, ln in enumerate(lines):
        if i >= keep_from:
            out.append(ln)
            continue
        try:
            agent = json.loads(ln).get("caller") == "agent"
        except (ValueError, AttributeError):
            agent = False
        if agent:
            out.append(ln)
    if sum(len(ln) + 1 for ln in out) > MAX_BYTES:  # agents alone fill it
        out = out[len(out) // 2:]
    return out


def recent(log: Path | None, hours: float = 24) -> list[dict]:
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
            if isinstance(e, dict) and isinstance(e.get("ts"), str) and e["ts"] >= cutoff:
                out.append(e)
        return out
    except Exception:
        return []


def line(e: dict) -> str:
    what = "sent" if e.get("sent") else "REFUSED"
    why = f' — "{e["reason"]}"' if e.get("reason") else ""
    return (f"{e.get('ts')}  {what}  {e.get('chars', 0):,} chars  {e.get('where')}  "
            f"{e.get('caller')}{(' ' + e['by']) if e.get('by') else ''}{why}")


def summary_line(log: Path | None, hours: float = 24) -> str | None:
    """One line for `brief` when an answer to an agent passed LIMIT, else None.
    Answers to scripts alone don't earn a line: a script that reads large
    answers every few minutes would put it in every brief, and a line that is
    always there stops being read. `errors --large-answers` lists them all."""
    got = recent(log, hours)
    agent = [e for e in got if e.get("caller") == "agent"]
    if not agent:
        return None
    refused = sum(1 for e in agent if not e.get("sent"))
    big = max(e.get("chars", 0) for e in got)
    return (f"--- {len(got)} answer{'s' if len(got) != 1 else ''} over {LIMIT:,} characters "
            f"in the last {hours:g}h: {len(agent)} to agents ({refused} refused), "
            f"{len(got) - len(agent)} to scripts; largest {big:,} "
            f"(`fornixdb errors --large-answers` lists them) ---")
