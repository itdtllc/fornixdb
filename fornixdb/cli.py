"""Command-line interface — the universal integration surface.

Any thinking AI that can run a shell command can use this memory. Output is
gist-first and terse by design: recall costs context, detail is on request.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from . import __version__, clock
from .consolidate import META_GC_KEEP_DAYS, mark_done, pair_evidence
from .consolidate import DUE_MIN_NEW, status as consolidate_status
from .core import (AUTO_CAPTURE_SOURCES, DEFAULT_MAX_CHARS,
                   FrozenStoreError, GIST_MAX_CHARS, MemoryStore, one_line)
from .db import DEFAULT_DB_ENV, KINDS, RELATIONS, REGISTRY_ENV, default_db_path
from .multistore import (CAPTURE_MODE_HELP, get_config, multi_brief, multi_recall,
                         multi_timeline, open_stores, resolve_ref, set_config,
                         shared_db_path)
from .timeparse import parse_when
from .value import transcripts_source


def fit_chars(lines: list[str], max_chars: int | None) -> tuple[list[str], int]:
    """Trim a list of output blocks to a character budget — recall costs the
    consuming AI context, so the consumer can say how much it can afford.
    Blocks are kept whole, best-first, until the budget; returns (kept,
    omitted_count). A first block longer than the entire budget is truncated
    rather than dropped — something beats nothing."""
    if not max_chars or max_chars <= 0:
        return lines, 0
    kept: list[str] = []
    used = 0
    for i, block in enumerate(lines):
        cost = len(block) + (1 if kept else 0)  # +1 for the joining newline
        if used + cost > max_chars:
            if not kept:
                return [block[:max(max_chars - 1, 1)] + "…"], len(lines) - 1
            return kept, len(lines) - i
        kept.append(block)
        used += cost
    return kept, 0


def _fmt_gist_line(m: dict) -> str:
    flag = " [superseded]" if m.get("superseded_time") else ""
    if m.get("stale_days"):  # old, never reinforced — verify before trusting
        flag += f" [stale {m['stale_days']}d]"
    if m.get("newer_on_server"):
        flag += " [a newer version is on the server: recall --hosted]"
    if m.get("neg_feedback"):  # marked irrelevant for a query like this one
        flag += " [downweighted]"
    if m.get("source") in AUTO_CAPTURE_SOURCES:  # machine-ingested, unreviewed
        flag += " [auto-captured]"
    if m.get("writer"):  # which agent put this in the shared tier
        flag += f" [by {m['writer']}]"
    if m.get("sent_by"):  # on a server: a computer sent it under that name
        flag += f" [sent by {m['sent_by']}, which is not that writer]"
    date = (m.get("event_time") or "")[:10]
    proj = f" ({m['project']})" if m.get("project") else ""
    sid = f"{m['_store']}:{m['id']}" if m.get("_store") else f"{m['id']}"
    if m.get("also_in"):  # the same fact deduped from another store
        flag += " (=" + ", ".join(f"#{x}" for x in m["also_in"]) + ")"
    return one_line(f"#{sid:<7} {date}  {m['kind'][:3]}{proj}{flag}  {m['gist']}")


import contextvars

# Set by a FornixDB server running a remote machine's CLI command (`/cli`):
# the client's name, stamped as `writer` on what that command stores.
REMOTE_WRITER: contextvars.ContextVar = contextvars.ContextVar("remote_writer",
                                                               default=None)
# ...and that machine's working directory, for project inference (the server's
# own cwd says nothing about where the remote session is working).
REMOTE_CWD: contextvars.ContextVar = contextvars.ContextVar("remote_cwd", default=None)
# ...and its host session, so a session is not told about its own task changes.
REMOTE_SESSION: contextvars.ContextVar = contextvars.ContextVar("remote_session",
                                                                default=None)

# ...and what that login may do: called with the parsed arguments before
# anything runs, it raises RemoteRefused.
REMOTE_GUARD: contextvars.ContextVar = contextvars.ContextVar("remote_guard", default=None)


class RemoteRefused(Exception):
    """A command the server does not run for this login."""


def remote_scope(args) -> str:
    """The scope a remote command needs, from its PARSED arguments (its raw
    words can say the same thing in other spellings)."""
    if args.cmd == "projects":
        return "memory.write" if args.apply else "memory.read"
    if args.cmd == "task":
        return "memory.read" if args.action in (None, "list", "show") else "memory.write"
    return "memory.read" if args.cmd in REMOTE_READ_VERBS else "memory.write"


# Verbs a remote machine may run on the server (`fornixdb <verb>` in remote
# mode). Memory operations only: none reads or writes a file or device.
REMOTE_READ_VERBS = frozenset({"recall", "timeline", "show", "lineage", "brief",
                               "topics", "stats", "projects", "secrets-scan"})
REMOTE_WRITE_VERBS = frozenset({"store", "supersede", "restore", "link", "jot", "candidates",
                                "remind", "due", "ack", "tag", "untag", "unlink", "set-gist",
                                "irrelevant", "helpful", "task"})


def _agent_label(store) -> str:
    """The writing agent's identity for shared-tier provenance (B3): the
    store's own label (`config store_label`), else its filename stem — the
    same fallback `usage` shows."""
    label = get_config(store, "store_label")
    if label:
        return label
    try:
        return Path(store.conn.execute(
            "PRAGMA database_list").fetchone()[2]).stem or "unknown"
    except Exception:
        return "unknown"


def _time_bound(p, text: str, which: str) -> str:
    """ISO date, or any parse_when phrase (span start for since, span end for
    until). Unparseable input is an error, never a silent empty result."""
    try:
        return datetime.fromisoformat(text).isoformat()
    except ValueError:
        pass
    try:
        s, e = parse_when(text)
        return (s if which == "since" else e).isoformat()
    except ValueError:
        p.error(f"--{which} {text!r} is not an ISO date or a time phrase")


def _row_block(m: dict) -> str:
    out = _fmt_gist_line(m)
    for ln in m.get("related") or []:
        out += f"\n        ↳ {ln['relation']} #{ln['id']}: {one_line(ln['gist'], 70)}"
    return out


def _print_rows(rows: list[dict], as_json: bool,
                max_chars: int | None = None) -> None:
    if as_json:  # a budget is a text-output concern; JSON stays complete
        print(json.dumps(rows, indent=2, default=str))
        return
    if not rows:
        print("(no memories found)")
        return
    blocks, omitted = fit_chars([_row_block(m) for m in rows], max_chars)
    for b in blocks:
        print(b)
    if omitted:
        print(f"(+{omitted} more — raise --max-chars or narrow the query)")


def registered_consumer_stores() -> list[Path]:
    """Existing consumer stores recorded in the machine registry, shared tier
    excluded. Used by the `configure` wizard so it can run with NO arguments:
    a machine usually has one store, but may have several (one per host AI).
    Paths only; non-existent and the shared tier are filtered out."""
    from .db import registry_path
    reg = registry_path()
    if reg is None or not reg.exists():
        return []
    try:
        paths = json.loads(reg.read_text() or "[]")
    except (OSError, ValueError):
        return []
    try:
        shared = str(shared_db_path().resolve())
    except OSError:
        shared = ""
    out: list[Path] = []
    for raw in paths:
        try:
            rp = Path(raw).expanduser()
            if not rp.exists() or str(rp.resolve()) == shared:
                continue
        except OSError:
            continue
        out.append(rp)
    return out


def resolve_configure_store(args, ask=input, out=print) -> None:
    """For `configure` with no explicit store, pick which one to configure so
    the launcher needs no arguments. Sets ``args.db`` in place.

    Respects an explicit --db / $FORNIXDB_DB (no-op). With exactly one
    registered store, selects it silently. With several, prints a numbered menu
    and asks (the wizard is interactive anyway). With none, leaves args.db None
    so the normal default / no-store guard handles it.
    """
    if args.db or os.environ.get(DEFAULT_DB_ENV):
        return
    stores = registered_consumer_stores()
    if not stores:
        return
    if len(stores) == 1:
        args.db = str(stores[0])
        return
    out("FornixDB found more than one store on this machine. Which to configure?")
    for i, p in enumerate(stores, 1):
        out(f"  {i}) {p.name}    ({p})")
    while True:
        try:
            raw = ask(f"Choose 1-{len(stores)}: ").strip()
        except (EOFError, KeyboardInterrupt):
            out("\nNo store chosen — aborted.")
            raise SystemExit(0)
        if raw.isdigit() and 1 <= int(raw) <= len(stores):
            args.db = str(stores[int(raw) - 1])
            return
        out(f"  '{raw}' is not 1-{len(stores)} — try again")


# reads that start a due background sync (see main)
_SYNC_ON_READ = frozenset({"brief", "recall", "timeline", "show", "lineage", "task"})


def main(argv: list[str] | None = None) -> int:
    """The command line. A read whose answer goes to an AI agent is held until
    it is complete, then sent only if it fits the large-answer guard (see
    answer_guard); anything else runs as it always has."""
    for _name in ("stdout", "stderr"):          # pythonw: no console (see _main)
        if getattr(sys, _name) is None:
            setattr(sys, _name, open(os.devnull, "w", encoding="utf-8"))
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    raw = sys.argv[1:] if argv is None else list(argv)
    from . import answer_guard as ag
    verb, rest = ag.split(raw)
    guard = ag.guarded(verb, rest)
    if not guard and not ag.counted(verb):
        try:
            return _main(raw)
        except Exception as e:
            return _failed(e, raw)
    kind, reason = ag.caller(), ag.reason_in(raw)
    hold = guard and kind == "agent"            # other answers are counted, never held
    real, real_err = sys.stdout, sys.stderr
    out = ag.Counter(real)
    held = io.StringIO() if hold else out
    sys.stdout, sys.stderr = held, ag.Counter(real_err)
    rc, exc = None, None
    try:
        rc = _main(raw)
    except BaseException as e:                  # argparse exits, errors: after the check
        exc = e
    finally:
        sys.stderr.flush()
        sys.stdout, sys.stderr = real, real_err
    chars = len(held.getvalue()) if hold else held.n
    refused = hold and chars > ag.LIMIT and not reason
    if hold and not refused:
        out.write(held.getvalue())
    out.flush()
    if chars > ag.LIMIT:
        db = ag.db_in(raw) or os.environ.get("FORNIXDB_DB")
        ag.record(db, where=f"cli {verb}", chars=chars, sent=not refused, caller_kind=kind,
                  reason=reason, by=ag.who() if kind == "agent" else None)
    if refused:
        print(ag.refusal(chars, verb), file=sys.stderr)
        return ag.EXIT
    if isinstance(exc, Exception):
        return _failed(exc, raw)
    if exc is not None:
        raise exc
    return rc


def _number(text: str) -> float:
    n = float(text)                         # ValueError: argparse says which option
    if not math.isfinite(n):
        raise argparse.ArgumentTypeError(f"{text!r} is not a number to work with")
    return n


_number.__name__ = "number"                 # as argparse names it: "invalid number value"


def _failed(exc: Exception, raw: list[str]) -> int:
    """A store that cannot be used, a file that is not there, a value no command
    can take: a sentence instead of a traceback. (The error log has it already.)
    A failure that is this program's own mistake still shows where it happened."""
    from . import answer_guard as ag
    from .db import shared_db_path, store_trouble
    why = None
    if isinstance(exc, sqlite3.DatabaseError):
        paths = [ag.db_in(raw) or default_db_path()]
        if "--no-shared" not in raw and shared_db_path().exists():
            paths.append(shared_db_path())
        why = store_trouble(exc, *paths)
    elif isinstance(exc, OSError) and exc.filename is not None:
        names = [str(n) or "an empty file name" for n in (exc.filename, exc.filename2)
                 if n is not None]
        why = f"{' -> '.join(names)}: {exc.strerror or exc}"
    elif isinstance(exc, FileNotFoundError):
        why = str(exc)
    elif isinstance(exc, OverflowError) and any(
            re.search(r"(?<!\w)(?:\d{10}|\d[\d.]*e\+?\d+\b)", w) for w in raw):
        why = "a number in this command is too large"
    elif isinstance(exc, UnicodeEncodeError) and "surrogates" in exc.reason and any(
            "\ud800" <= ch <= "\udfff" for w in raw for ch in w):
        why = "the text in this command holds a broken character; type it again"
    if why is None:
        raise exc
    print(f"fornixdb: {why}", file=sys.stderr)
    return 1


def _main(argv: list[str] | None = None) -> int:
    # pythonw (the hidden Windows timer) runs with no console: print() would
    # raise, so anything said goes nowhere instead
    for _name in ("stdout", "stderr"):
        if getattr(sys, _name) is None:
            setattr(sys, _name, open(os.devnull, "w", encoding="utf-8"))
    # Windows consoles default to legacy code pages (cp1252) that can't print
    # the CLI's own output (e.g. the → in link lines), let alone stored CJK or
    # emoji. The data layer is UTF-8 throughout; make the console match.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    guard = REMOTE_GUARD.get()
    p = argparse.ArgumentParser(
        prog="fornixdb",
        description="A persistent, human-like memory for any AI. Gist-first recall "
                    "by subject or time; detail on request.",
    )
    p.add_argument("--db", help=f"store path (default: $FORNIXDB_DB or {default_db_path()})")
    p.add_argument("--no-shared", action="store_true",
                   help="this store only; skip the machine-level shared tier "
                        f"($FORNIXDB_SHARED_DB or {shared_db_path()})")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--create", action="store_true",
                   help="allow creating a new store at the default path "
                        "(otherwise only 'init' creates the default store, so a "
                        "read-only command never litters ~/.fornixdb)")
    p.add_argument("--version", action="version", version=f"fornixdb {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create/verify the store")

    sp = sub.add_parser("store", help="store a memory")
    sp.add_argument("--shared", action="store_true",
                    help="write to the machine-level shared tier (owner facts/preferences "
                         "every agent should know) instead of this agent's store")
    sp.add_argument("text", nargs="?", help="the gist, when --gist is not used")
    sp.add_argument("--gist",
                    help=f"one-line summary (always recalled first); over "
                         f"{GIST_MAX_CHARS} chars the overflow is moved into "
                         f"--detail, so write the headline here and the rest there")
    sp.add_argument("--detail", help="full detail (recalled on drill-down)")
    sp.add_argument("--kind", choices=KINDS, default="semantic")
    sp.add_argument("--name", help="optional unique slug handle")
    sp.add_argument("--supersedes", action="append", default=[], metavar="ID",
                    help="id or name of a memory this one replaces (kept as history; "
                         "repeatable)")
    sp.add_argument("--topic", action="append", default=[], help="repeatable")
    sp.add_argument("--project")
    sp.add_argument("--event-time", help="when it happened (ISO, or a phrase such as "
                                             "'yesterday 3pm'; default now)")
    sp.add_argument("--event-time-end", help="end of span, e.g. for sessions")
    sp.add_argument("--session-id")
    sp.add_argument("--salience", type=_number, default=0.5)
    sp.add_argument("--source", default="cli")
    sp.add_argument("--source-ref")

    rp = sub.add_parser("recall", help="recall by subject (ranked gists)")
    rp.add_argument("query")
    rp.add_argument("--limit", type=int, default=10)
    rp.add_argument("--kind", choices=KINDS)
    rp.add_argument("--project")
    rp.add_argument("--when", help='combine with a time window: "last month", "may", …')
    rp.add_argument("--since", help="window start (ISO date or time phrase)")
    rp.add_argument("--until", help="window end (ISO date or time phrase)")
    rp.add_argument("--related", action="store_true",
                    help="show each hit's 1-hop linked memories")
    rp.add_argument("--all", action="store_true", help="include superseded memories")
    rp.add_argument("--topic", action="append", default=[],
                    help="only memories carrying this topic (repeatable: any of them)")
    rp.add_argument("--exclude-topic", action="append", default=[],
                    help="never memories carrying this topic (repeatable)")
    rp.add_argument("--order", choices=("relevance", "recent"), default="relevance",
                    help="relevance (default) ranks by subject; recent returns "
                         "keyword matches newest first — for \"have I done this "
                         "lately?\" checks")
    rp.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS,
                    help=f"character budget for the output (recall costs the "
                         f"consuming AI context); whole hits kept best-first. "
                         f"Default {DEFAULT_MAX_CHARS}; 0 = unlimited")
    rp.add_argument("--hosted", action="store_true",
                    help="ask the server this store syncs with, not the local store")

    tp = sub.add_parser("timeline", help='recall by time: fornixdb timeline "last thursday"')
    tp.add_argument("when", nargs="?", help='"yesterday", "last thursday", "2026-06-05", ...')
    tp.add_argument("--since", help="explicit ISO start")
    tp.add_argument("--until", help="explicit ISO end")
    tp.add_argument("--kind", choices=KINDS)
    tp.add_argument("--project")
    tp.add_argument("--limit", type=int, default=50)
    tp.add_argument("--topic", action="append", default=[],
                    help="only memories carrying this topic (repeatable: any of them)")
    tp.add_argument("--exclude-topic", action="append", default=[],
                    help="never memories carrying this topic (repeatable)")
    tp.add_argument("--current", action="store_true",
                    help="only memories no newer one replaced (the newest edition of "
                         "each status note, not every edition)")
    tp.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS,
                    help=f"character budget for the output. "
                         f"Default {DEFAULT_MAX_CHARS}; 0 = unlimited")
    tp.add_argument("--hosted", action="store_true",
                    help="ask the server this store syncs with, not the local store")

    erp = sub.add_parser("errors", help="FornixDB failures that callers swallowed "
                                        "(the error_log.jsonl beside the store)")
    erp.add_argument("--hours", type=_number, default=24 * 7,
                     help="how far back to list (default: 168 = one week)")
    erp.add_argument("--large-answers", action="store_true",
                     help="list the answers over 50,000 characters instead: sent to "
                          "agents with a reason, refused, or read by scripts")

    rm = sub.add_parser("remind", help='prospective memory: fornixdb remind '
                                       '"talk to Joe about his vacation plans" --when "tomorrow 9am"')
    rm.add_argument("what", help="the intention to surface when it's time")
    rm.add_argument("--when", required=True,
                    help='"in 20 minutes", "tomorrow morning", "friday at 3pm", ISO')
    rm.add_argument("--urgent", action="store_true",
                    help="nag every few minutes until acknowledged (fornixdb ack); "
                         "dials: config nag_interval_minutes / nag_max_attempts")
    rm.add_argument("--project")
    rm.add_argument("--topic", action="append", default=[], help="repeatable")

    dp = sub.add_parser("due", help="reminders that have come due (marks them "
                                    "delivered; --peek to look without consuming)")
    dp.add_argument("--peek", action="store_true",
                    help="don't mark delivered — just look")
    dp.add_argument("--upcoming", type=_number, metavar="HOURS", default=None,
                    help="also list undelivered reminders due within HOURS")
    dp.add_argument("--audit", action="store_true",
                    help="every reminder ever stored with its truthful status "
                         "(scheduled / suppressed-by-supersede / delivered / "
                         "missed) — read-only, delivers nothing")

    sub.add_parser("ack", help="acknowledge nagging urgent reminders (stops the "
                               "repeats; hosts call this on any owner turn)")

    tsk = sub.add_parser("task", help="shared tasks: what is open and done, for every "
                                      "session and computer (one copy, on the server "
                                      "when this store syncs with one)")
    tsk.add_argument("action", nargs="?",
                     choices=["list", "show", "add", "done", "reopen", "close"],
                     help="list (the default); add: a new task, or more steps for one; "
                          "done / reopen: one step; close: the whole task")
    tsk.add_argument("name", nargs="?", help="the task's short name, such as release-notes")
    tsk.add_argument("step", nargs="*", help="done / reopen: the step's number or text; "
                                             "add: the steps, each in quotes")
    tsk.add_argument("--title", help="what the task is, in one line")
    tsk.add_argument("--note", help="with done: how it was confirmed")
    tsk.add_argument("--project", help="default: from the working directory ('' = none)")
    tsk.add_argument("--all", action="store_true", help="list finished tasks too")

    rgp = sub.add_parser(
        "registry", help="capability registry: who can do what, under the owner's limits. "
                         "`registry \"who can turn speech into text\"` looks one up")
    rgp.add_argument("words", nargs="*", metavar="NEED or ACTION NAME ...",
                     help="a need to look up (the default), or one of: map, here, list, show, "
                          "add, set, address, seen, record, admit (or confirm), decline, retire, "
                          "remove-rule (the owner takes a limit line off), "
                          "rename, capability, conflicts, settle; start, release and stop NAME "
                          "(ask for a member to be running, say you are done with it, keep it "
                          "down on purpose); wanted, starting NAME, not-now NAME (for whoever "
                          "starts members on a computer); goal open \"WHAT YOU WANT DONE\" (you "
                          "are using several members for it), then goal done|partly|failed|"
                          "wrong|dropped \"what happened\"; goal alone lists the latest, "
                          "goal show g3f9c1 shows one. With nothing: the map")
    rgp.add_argument("--kind", help="session, local-model, hosted-model, program, service, "
                                    "person (a filter when looking up)")
    rgp.add_argument("--nature", help="fixed, fuzzy or mixed")
    rgp.add_argument("--purpose", help="what it is for, in one line")
    rgp.add_argument("--effect", help="answers, local or shared: the most it may change "
                                      "(a filter when looking up: this much or less)")
    rgp.add_argument("--effect-note", help="one line on the effect, such as 'can deploy'")
    rgp.add_argument("--data", help="computer, network or outside: where data goes "
                                    "(a filter when looking up: this far or less)")
    rgp.add_argument("--rule", action="append",
                     help="a limit line (repeatable): a suggestion until the owner, admitting "
                          "the member, marks it as their own; with --observed, something "
                          "seen to happen")
    rgp.add_argument("--observed", action="store_true",
                     help="the --rule lines are things seen to happen, dated now")
    rgp.add_argument("--super", help="its super identity: the one name its twins in other "
                                     "places share (default: its own name)")
    rgp.add_argument("--place", action="append", metavar="KIND=VALUE",
                     help="where it is, outermost first (repeatable): computer=laptop "
                          "--place folder=~/work/notes. --place '' clears it. Give another "
                          "computer's folder in full: ~ means this computer's home")
    rgp.add_argument("--run", help="always or on-demand ('' = doesn't apply)")
    rgp.add_argument("--start", help="how to start it, in one line an agent can carry out")
    rgp.add_argument("--stop", help="how to stop it, in one line")
    rgp.add_argument("--keeper", choices=["yes", "no"],
                     help="it starts and restarts the members on its computer (one per "
                          "computer; on an admitted member this waits for the owner)")
    rgp.add_argument("--via", help="it is reached only through this provider ('' = not)")
    rgp.add_argument("--needs-ok", choices=["yes", "no"], help="the owner's OK first?")
    rgp.add_argument("--good-at", help="what it does well")
    rgp.add_argument("--ended", action="store_true",
                     help="with `here`: this session is closing (for a host without hooks, "
                          "which names its session in FORNIXDB_SESSION_ID)")
    rgp.add_argument("--poor-at", help="what it does badly or not at all")
    rgp.add_argument("--example", action="append", help="an example request (repeatable)")
    rgp.add_argument("--check", help="how to check its result; goal: how you know how it went")
    rgp.add_argument("--describe-at", help="where to ask it what it offers, if it can say")
    rgp.add_argument("--model", help="the model behind it")
    rgp.add_argument("--model-version", help="that model's version")
    rgp.add_argument("--capability", action="append", help="a capability it offers (repeatable)")
    rgp.add_argument("--computer", help="its computer (a filter when looking up)")
    rgp.add_argument("--method", help="address: message, mcp, http, command, folder, in-person")
    rgp.add_argument("--endpoint", help="address: session name, URL, command or path")
    rgp.add_argument("--outcome", help="record, release: done, partly, declined, redirected, "
                                      "failed, wrong (goal takes its result as a word)")
    rgp.add_argument("--rule-cited", action="store_true",
                     help="record, release: it cited a rule")
    rgp.add_argument("--note", help="record, release, goal: a line more")
    rgp.add_argument("--memory", type=int, help="record: a memory id with the detail")
    rgp.add_argument("--with", dest="with_", action="append", metavar="NAME[=PART]",
                     help="goal: a member that had a part, to record a finished goal in one "
                          "line (repeatable): goal done \"GOAL\" --with NAME=\"its part\"")
    rgp.add_argument("--what-for", help="capability: what it is for")
    rgp.add_argument("--not-for", help="capability: what it is not for")
    rgp.add_argument("--confirmed", action="store_true",
                     help="looking up: only providers whose limits the owner confirmed")
    rgp.add_argument("--all", action="store_true", help="list: retired ones too; admit --all: every proposed member, "
                          "one yes on your terminal; settle --all: every conflict")
    rgp.add_argument("--by", help="who is writing (default: this store's label and session)")

    hp = sub.add_parser("show", help="full detail of one memory (reinforces it)")
    hp.add_argument("ref", help="memory id or name")
    hp.add_argument("--no-reinforce", action="store_true")
    hp.add_argument("--hosted", action="store_true",
                    help="ask the server this store syncs with, not the local store")
    hp.add_argument("--local", action="store_true",
                    help="only this store: don't ask the server when it isn't here")

    lgp = sub.add_parser("lineage", help="how a status memory got here — its "
                                         "supersede chain, newest first")
    lgp.add_argument("ref", help="memory id or name (any edition — old or current)")
    lgp.add_argument("--depth", type=int, default=25, help="max editions to walk")
    lgp.add_argument("--hosted", action="store_true",
                    help="ask the server this store syncs with, not the local store")
    lgp.add_argument("--local", action="store_true",
                     help="only this store: don't ask the server when it isn't here")

    pjp = sub.add_parser("projects", help="project labels in the store, and which "
                                          "of them are spellings of one project")
    pjp.add_argument("--normalize", action="store_true",
                     help="rewrite each label to its canonical spelling "
                          "(DRY RUN — shows the rewrites and changes nothing)")
    pjp.add_argument("--apply", action="store_true",
                     help="with --normalize, actually write the rewrites")

    up = sub.add_parser("supersede", help="newer memory replaces older (older kept, tombstoned)")
    up.add_argument("old_id", help="memory id or name")
    up.add_argument("new_id", help="memory id or name")

    rsp = sub.add_parser("restore", help="bring a forgotten or wrongly replaced memory "
                                         "back, as a live copy (the old row stays as history)")
    rsp.add_argument("ref", help="memory id or name")

    lp = sub.add_parser("link", help="link two memories")
    lp.add_argument("memory_id", help="memory id or name")
    lp.add_argument("related_id", help="memory id or name")
    lp.add_argument("--relation", choices=RELATIONS, default="relates")

    ulp = sub.add_parser("unlink", help="take back a link made by mistake (both memories stay)")
    ulp.add_argument("memory_id", help="memory id or name")
    ulp.add_argument("related_id", help="memory id or name")
    ulp.add_argument("--relation", choices=RELATIONS,
                     help="which one, when the two have several links")

    jp = sub.add_parser("jot", help="stage a raw thought for later review (cheap "
                                    "mid-work capture, not yet a memory)")
    jp.add_argument("note")
    kp = sub.add_parser("candidates", help="list/discard jotted candidates "
                                           "(promote keepers with `store`)")
    kp.add_argument("--discard", type=int, nargs="+", help="candidate ids to drop")
    kp.add_argument("--clear", action="store_true", help="drop all pending")

    bp = sub.add_parser("brief", help="session-start context brief (recent + salient)")
    bp.add_argument("--project")
    bp.add_argument("--days", type=int, default=7)

    ep = sub.add_parser("embed", help="backfill vector embeddings (needs optional deps)")
    ep.add_argument("--refresh-senses", action="store_true",
                    help="re-embed all sense-capture rows (sight/sound/feel) so "
                         "stores created before the modality-prefix change pick "
                         "it up — backfill alone skips rows that already have "
                         "vectors")
    ep.add_argument("--batch", type=int, default=64)

    np = sub.add_parser("consolidate",
                        help="consolidation status / AI worklist / mark a pass done")
    np.add_argument("action", nargs="?", default="status",
                    choices=["status", "propose", "done"])

    dp = sub.add_parser("dream",
                        help="sleep/dream mode: one narrated consolidation pass "
                             "(status + worklist; headlines outdated memories, "
                             "chronic push-noise + new connections to weave; "
                             "opening a pass refreshes push use-credit from "
                             "transcripts)")
    dp.add_argument("--weave", action="store_true",
                    help="also CREATE the proposed new associative links "
                         "(non-destructive — adds 'relates' links, changes nothing else)")
    dp.add_argument("--passes", type=int, default=1, metavar="N",
                    help="with --weave: keep weaving until the backlog is empty "
                         "or N passes have run. A pass proposes a reviewable "
                         "number of pairs, so clearing a real backlog takes many "
                         "— on a lived-in store that was 24 runs by hand")
    dp.add_argument("--done", action="store_true",
                    help="close the pass: report what was reconciled (wake summary) "
                         "and reset the DUE clock")

    ip = sub.add_parser("irrelevant",
                        help="negative feedback: a recalled memory was wrong for a "
                             "query — downweight it for similar queries only")
    ip.add_argument("ref", nargs="?", help="memory id, 'shared:id', or name")
    ip.add_argument("query", nargs="?", help="the query it was irrelevant to")
    ip.add_argument("--list", action="store_true", dest="list_feedback",
                    help="show feedback rows (optionally for one memory)")
    ip.add_argument("--retract", type=int, metavar="FEEDBACK_ID",
                    help="tombstone one feedback row (memory ranks normally again)")

    fp = sub.add_parser("helpful",
                        help="positive feedback: a recalled memory actually helped "
                             "— endorse it (ranks higher everywhere, resists staleness)")
    fp.add_argument("ref", help="memory id, 'shared:id', or name")

    gp = sub.add_parser("tag", help="add a topic to a memory")
    gp.add_argument("memory_id", type=int)
    gp.add_argument("topic")

    ug = sub.add_parser("untag",
                        help="take a topic off a memory (removes an edge, never "
                             "the memory; the topic name goes too if it was the "
                             "last one carrying it)")
    ug.add_argument("memory_id", type=int)
    ug.add_argument("topic")

    sg = sub.add_parser("set-gist", help="rewrite a gist in place (consolidation; "
                                         "meaning changes use store+supersede instead)")
    sg.add_argument("ref", help="memory id or name")
    sg.add_argument("gist")

    yp = sub.add_parser("tier", help="retention tiers: status / mechanical tier-down")
    yp.add_argument("action", nargs="?", default="status", choices=["status", "down"])
    yp.add_argument("--dry-run", action="store_true")

    dg = sub.add_parser("budget", help="disk budget (config disk_budget_mb / "
                                       "budget_policy): status / enforce the cap / "
                                       "one-shot shrink to a target size")
    dg.add_argument("action", nargs="?", default="status",
                    choices=["status", "enforce", "shrink"])
    dg.add_argument("mb", nargs="?", type=_number,
                    help="shrink target in MB (shrink only) — TRUE deletion to "
                         "reach it; the standing cap/policy are not changed")
    dg.add_argument("--dry-run", action="store_true")

    vp = sub.add_parser("eval", help="recall-quality eval: score a golden-query "
                                     "file against this store (primary only)")
    vp.add_argument("golden", help="JSONL of {query, expect:[id|name], k?, kind?, note?}")
    vp.add_argument("--verbose", action="store_true", help="show passing cases too")
    vp.add_argument("--keyword-only", action="store_true",
                    help="score without vectors (the no-model baseline)")
    vp.add_argument("--min-hitk", type=_number,
                    help="exit 1 if hit@k falls below this fraction (CI fence)")
    vp.add_argument("--max-drift", type=int,
                    help="exit 1 if more than N rank1-asserted cases have "
                         "slipped below rank 1 (re-ranking drift fence)")
    vp.add_argument("--record", metavar="PATH",
                    help="append this run to a JSONL history (track precision "
                         "as the live store grows; personal data, keep by the store)")
    vp.add_argument("--max-leaks", type=int,
                    help="exit 1 if more than N abstain cases leaked (recall "
                         "returned a hit when it should have reported nothing)")

    ap = sub.add_parser("answer-eval", help="end-to-end A/B: does recall improve "
                                            "the AI's ANSWER (not just ranking)?")
    ap.add_argument("golden", help="JSONL of {query, answer_contains:[...], k?, "
                                   "kind?, when?, match?, note?}")
    ap.add_argument("--model", default="claude-opus-5-6",
                    help="Claude model for the default answerer")
    ap.add_argument("--keyword-only", action="store_true",
                    help="recall without vectors (the no-model retrieval baseline)")
    ap.add_argument("--verbose", action="store_true", help="show every case")
    ap.add_argument("--record", metavar="PATH",
                    help="append this run to a JSONL history (track lift as the "
                         "live store grows; personal data, keep by the store)")
    ap.add_argument("--min-lift", type=_number,
                    help="exit 1 if lift falls below this fraction (CI fence)")
    ap.add_argument("--max-regress", type=int,
                    help="exit 1 if more than N cases regressed (recall made a "
                         "right answer wrong)")

    bp = sub.add_parser("benefit", help="marginal value vs the flat markdown "
                                        "memory: what FornixDB holds that MEMORY.md lost")
    bp.add_argument("--memory-md", required=True,
                    help="path to the flat MEMORY.md index")
    bp.add_argument("--memory-dir", required=True,
                    help="dir of topic .md files (the flat system on disk)")
    bp.add_argument("--golden", help="also count prevented surprises on these "
                                     "golden questions")
    bp.add_argument("--cap-chars", type=int,
                    help="MEMORY.md session-start load cap (default 24400)")

    cp = sub.add_parser("config", help="show ALL settings (no args), or get/set "
                                       "one (e.g. config capture_mode suggest)")
    cp.add_argument("key", nargs="?")
    cp.add_argument("value", nargs="?")
    cp.add_argument("--shared", action="store_true", help="apply to the shared tier")

    lvp = sub.add_parser("level", help="operating-levels ladder (L0–L6): show "
                                       "it, set a rung (level L3), or toggle one "
                                       "(level L4 off)")
    lvp.add_argument("level", nargs="?",
                     help="L0–L6; omit to show the ladder and current rung")
    lvp.add_argument("state", nargs="?", choices=["on", "off"],
                     help="toggle just this one level on/off (cumulative); "
                          "omit to set the rung to this level")
    lvp.add_argument("--shared", action="store_true",
                     help="apply to the shared tier")

    sub.add_parser("configure", help="interactive wizard: walk through every "
                                     "setting and apply changes after a confirm")

    drp = sub.add_parser("doctor", help="health check: schema, host hooks, and "
                                        "suggested default settings")
    drp.add_argument("--apply-suggested", action="store_true",
                     help="set the recommended defaults that aren't satisfied yet "
                          "(e.g. a disk-space cap scaled to this device)")

    ng = sub.add_parser("ingest", help="follow a host AI's native memory dir "
                                       "(additive); set ingest_mode / native_dir")
    ng.add_argument("--mode", choices=["explicit", "passive", "both"],
                    help="explicit = no background automation; passive/both = "
                         "auto-ingest + session capture run on the hook")
    ng.add_argument("--dir", help="native memory directory to follow")
    ng.add_argument("--run", action="store_true", help="ingest now (any mode)")

    flp = sub.add_parser("feel", help="proprioception: capture a sensor reading "
                                      "as memory. No arg = the Mac's power/battery "
                                      "state now; a string = that reading. --live "
                                      "runs the change-gated loop.")
    flp.add_argument("reading", nargs="?",
                     help="a reading to feel (e.g. \"lid closed\"); omit to read "
                          "the Mac battery via pmset")
    flp.add_argument("--sensor", default="power",
                     help="sensor name the memory is filed under (default: power)")
    flp.add_argument("--live", action="store_true",
                     help="watch the battery and commit on every state change "
                          "(+ heartbeat); Ctrl-C stops cleanly")
    flp.add_argument("--seconds", type=_number, default=60.0,
                     help="--live: how long to watch (default 60)")
    flp.add_argument("--interval", type=_number, default=5.0,
                     help="--live: seconds between samples (default 5)")
    flp.add_argument("--heartbeat", type=_number, default=300.0,
                     help="--live: commit a proof row after this much quiet "
                          "(default 300; 0 disables)")
    flp.add_argument("--percent-step", type=int, default=5,
                     help="--live: bucket charge %% to this step so drift doesn't "
                          "commit (default 5; 1 keeps every point)")
    flp.add_argument("--project", help="file the memories under a project")

    wtp = sub.add_parser("watch", help="vision: watch a stream (screen / camera "
                                       "/ video file) and commit only salient "
                                       "frames as memories. Owner-started; "
                                       "Ctrl-C stops cleanly.")
    wtp.add_argument("--source", default="screen",
                     help="screen (default, zero-permission) | camera (prompts "
                          "for camera access) | a video-file path")
    wtp.add_argument("--seconds", type=_number, default=60.0,
                     help="how long to watch (default 60)")
    wtp.add_argument("--rate", type=_number,
                     help="sampling rate in Hz (default 2 camera/file, 1 screen)")
    wtp.add_argument("--window", type=_number, default=30.0,
                     help="MAX event-time window per memory in seconds "
                          "(default 30; a scene change cuts the window earlier)")
    wtp.add_argument("--threshold", type=_number,
                     help="salience-gate commit distance (default 0.20, "
                          "field-tuned for camera+CLIP; lower = more sensitive)")
    wtp.add_argument("--max-commits", type=int,
                     help="stop after this many committed memories")
    wtp.add_argument("--project", help="file the memories under a project")

    rcp = sub.add_parser("recaption", help="dream-pass captioning: fill real "
                                           "captions on watch keyframes that "
                                           "were committed under a templated "
                                           "placeholder (needs a local VLM)")
    rcp.add_argument("--dry-run", action="store_true",
                     help="list the keyframes awaiting a caption and stop "
                          "(model-free — no VLM loaded)")
    rcp.add_argument("--limit", type=int,
                     help="caption at most this many keyframes this pass")
    rcp.add_argument("--model",
                     help="local VLM model id for the captioner "
                          "(default: the Mac adapter's default)")

    lkp = sub.add_parser("look", help="vision: look ONCE right now and describe "
                                      "the current frame — a synchronous, "
                                      "gate-free snapshot (needs a local VLM). "
                                      "Ephemeral unless --remember.")
    lkp.add_argument("--source", default="camera",
                     help="camera (default) | camera:N | screen | a video-file path")
    lkp.add_argument("--model",
                     help="local VLM model id for the captioner "
                          "(default: the Mac adapter's default)")
    lkp.add_argument("--remember", action="store_true",
                     help="also store the look as a see memory (default: answer "
                          "only, nothing saved)")
    lkp.add_argument("--keep-keyframe", action="store_true",
                     help="keep the still on disk (default: caption then delete)")
    lkp.add_argument("--project", help="file the memory under a project "
                                       "(with --remember)")

    svp = sub.add_parser("serve", help="serve this store as a remote MCP server "
                                       "(Streamable HTTP + OAuth); see `server init`")
    svp.add_argument("--host", default="127.0.0.1")
    svp.add_argument("--port", type=int, default=8765)
    svp.add_argument("--auth-db", help="credentials file (default: auth.db beside the store)")
    svp.add_argument("--tls-cert", help="certificate (PEM) for serving https directly")
    svp.add_argument("--tls-key", help="private key (PEM) for --tls-cert")
    svp.add_argument("--insecure-lan", action="store_true",
                     help="allow plain http on a non-loopback address (trusted LAN only)")
    svp.add_argument("--trust-proxy", action="store_true",
                     help="behind a local reverse proxy: take the client address "
                          "from X-Forwarded-For")
    svp.add_argument("--with-shared", action="store_true",
                     help="also answer from this computer's own shared memories "
                          "(its shared tier); left out by default")
    svp.add_argument("--timezone", metavar="ZONE",
                     help="the owner's time zone, such as America/Chicago, when this computer's "
                          "clock is set to another (or FORNIXDB_TIMEZONE): times are stored "
                          "and reminders come due by it")
    srp = sub.add_parser("server", help="set up and manage the remote server's "
                                        "owner login and clients")
    srp.add_argument("--auth-db", help="credentials file (default: auth.db beside the store)")
    ssub = srp.add_subparsers(dest="server_cmd", required=True)
    si = ssub.add_parser("init", help="set the owner password, a new authenticator "
                                      "secret, and the public URL")
    si.add_argument("--public-url", required=True,
                    help="the https URL clients use, e.g. https://memory.example.com "
                         "(http://127.0.0.1:8765 for local testing)")
    si.add_argument("--allow-redirect", action="append", default=[],
                    help="an extra OAuth redirect URI a web client may use (repeatable)")
    st = ssub.add_parser("token", help="personal bearer tokens for hand-configured clients")
    stsub = st.add_subparsers(dest="token_cmd", required=True)
    stc = stsub.add_parser("create", help="make a client + token (shown once)")
    stc.add_argument("--name", required=True, help="client name, stamped on its writes")
    stc.add_argument("--scope", default="memory.read memory.write",
                     help="space-separated: memory.read memory.write owner-admin")
    stc.add_argument("--assistant", action="store_true",
                     help="the token is for an AI assistant (a local model, an agent, a "
                          "script), not for a computer: its notes reach the computers' "
                          "inboxes, and it can't sync a store")
    stc.add_argument("--out", metavar="FILE",
                     help="write the token to FILE (owner-only, must not exist) "
                          "and print nothing secret")
    srd = ssub.add_parser("redirects", help="OAuth redirect URIs web clients may use "
                                            "(changed in place: the login is kept)")
    srd.add_argument("--add", action="append", default=[], metavar="URL")
    srd.add_argument("--remove", action="append", default=[], metavar="URL")
    ssub.add_parser("clients", help="list clients: name, kind, last seen, calls")
    sr = ssub.add_parser("revoke", help="cut a client off now (its tokens stop working)")
    sr.add_argument("client", help="client id or name")
    sin = ssub.add_parser("introduce", help="make a one-time code (10 minutes) that "
                                            "introduces an assistant, e.g. \"Web Assistant\", as "
                                            "a sender of notes; give it to that assistant")
    sin.add_argument("name")
    ssn = ssub.add_parser("senders", help="who was introduced, and whether only their "
                                          "notes are delivered")
    ssn.add_argument("--end", metavar="NAME", help="stop a sender now")
    sng = ssn.add_mutually_exclusive_group()
    sng.add_argument("--introduced-only", action="store_true",
                     help="deliver notes only from assistants you introduced")
    sng.add_argument("--accept-any", action="store_true",
                     help="deliver notes from every connected assistant (the default)")
    ssub.add_parser("lock", help="refuse every token until unlock")
    ssub.add_parser("unlock", help="accept tokens again")
    ssub.add_parser("status", help="public URL, lock state, client count, login holds")
    slg = ssub.add_parser("logins", help="refused owner logins and the sources held "
                                         "by backoff; --clear lifts the holds")
    slg.add_argument("--clear", action="store_true",
                     help="lift every login hold and reset the global breaker "
                          "(or only --ip's hold)")
    slg.add_argument("--ip", help="with --clear: lift only this address's hold")
    slg.add_argument("-n", type=int, default=20, help="how many recent refusals to list")
    sdv = ssub.add_parser("devices", help="browsers known from an owner login (their "
                                          "logins skip the holds strangers cause)")
    sdv.add_argument("--revoke", metavar="ID", help="forget one device ('all' for every one)")
    stt = ssub.add_parser("trust", help="addresses whose owner logins are never held "
                                        "(behind a router's NAT hairpin your LAN shows "
                                        "as your public IP)")
    stt.add_argument("--add", action="append", default=[], metavar="IP_OR_NET")
    stt.add_argument("--remove", action="append", default=[], metavar="IP_OR_NET")
    mgp = sub.add_parser("merge", help="merge another store into this one "
                                       "(history, links, topics kept; safe to re-run)")
    mgp.add_argument("source", help="path of the store to merge in (never modified, "
                                    "except that it is given an id if it has none)")
    mgp.add_argument("--label", help="name stamped as `writer` on merged rows that have "
                                     "none (default: the source file's name)")
    mgp.add_argument("--shared", action="store_true",
                     help="merge into this machine's shared tier instead of --db")
    mgp.add_argument("--dry-run", action="store_true",
                     help="do the whole merge, report it, then roll it back")
    psp = sub.add_parser("push", help="move this store into a hosted FornixDB server "
                                      "(resumable upload, then a merge on the server)")
    psp.add_argument("--to", metavar="URL",
                     help="the server, e.g. https://memory.example.com "
                          "(default: $FORNIXDB_URL)")
    psp.add_argument("--token-file", help="file holding an owner-admin token "
                                          "(default: $FORNIXDB_TOKEN)")
    psp.add_argument("--label", help="writer stamped on pushed rows that have none "
                                     "(default: the token's client name)")
    psp.add_argument("--shared", action="store_true",
                     help="push this machine's shared tier instead of --db")
    psp.add_argument("--dry-run", action="store_true",
                     help="upload and merge on the server, report, then roll back")
    psp.add_argument("--freeze", action="store_true",
                     help="after a successful push, make the local store read-only "
                          "(only once this machine's sessions use the server)")
    psp.add_argument("--ca-file", help="CA certificate (PEM) for a server with a "
                                       "private certificate")
    psp.add_argument("--insecure-lan", action="store_true",
                     help="allow plain http to a non-loopback server (trusted LAN only)")
    syp = sub.add_parser("sync", help="local-first: send this store's memories to a "
                                      "FornixDB server (opt-in; see `sync set`)")
    syw = syp.add_mutually_exclusive_group()
    syw.add_argument("--push-only", action="store_true",
                     help="with set (the default): memories go up and are not copied "
                          "down; only corrections to what this store holds come back. "
                          "Read the rest with `recall --hosted`")
    syw.add_argument("--two-way", action="store_true",
                     help="with set: also copy every memory on the server into this "
                          "store")
    syp.add_argument("--inbox", metavar="TOPIC", action="append", nargs="?", const="",
                     help="with set: turn the inbox back on after --no-inbox. It is on "
                          "by default and needs no TOPIC: the server names it after "
                          "this computer's token")
    syp.add_argument("--inbox-from", metavar="WRITER", action="append",
                     help=argparse.SUPPRESS)          # for a TOPIC set by hand
    syp.add_argument("--no-inbox", action="store_true",
                     help="with set: don't fetch the notes assistants leave for this "
                          "computer (keeps those already here)")
    syp.add_argument("action", nargs="?", default="now",
                     choices=("now", "set", "status", "off", "timer"),
                     help="now (default): sync once. set: start syncing this store "
                          "with --to. status. off: stop syncing (the store keeps "
                          "everything it has). timer [on|off]: the background timer "
                          "that syncs every few minutes outside any session")
    syp.add_argument("timer_state", nargs="?", choices=("on", "off", "status"),
                     help=argparse.SUPPRESS)
    syp.add_argument("--to", metavar="URL", help="with set: the server, e.g. "
                                                 "https://memory.example.com")
    syp.add_argument("--token-file", help="with set: file holding a token with "
                                          "memory.read + memory.write "
                                          "(default: $FORNIXDB_TOKEN)")
    syp.add_argument("--ca-file", help="with set: CA certificate (PEM) for a server "
                                       "with a private certificate")
    syp.add_argument("--insecure-lan", action="store_true",
                     help="with set: allow plain http to a non-loopback server")
    syp.add_argument("--quiet", action="store_true",
                     help="print nothing (background runs); errors go to `sync status`")
    syp.add_argument("--config", help=argparse.SUPPRESS)  # the timer's: where sync.json is
    syp.add_argument("--registry", help=argparse.SUPPRESS)  # the timer's: a moved store registry
    rmp = sub.add_parser("remote", help="point this machine's Claude Code hooks at a "
                                        "FornixDB server (after `push`)")
    rsub = rmp.add_subparsers(dest="remote_cmd", required=True)
    rset = rsub.add_parser("set", help="save the server URL + token (owner-only file); "
                                       "the hooks use it from their next run")
    rset.add_argument("--to", metavar="URL", required=True)
    rset.add_argument("--token-file", help="file holding a memory.read+memory.write "
                                           "token (default: $FORNIXDB_TOKEN)")
    rset.add_argument("--ca-file", help="CA certificate (PEM) for a private certificate")
    rset.add_argument("--insecure-lan", action="store_true",
                      help="allow plain http to a non-loopback server (trusted LAN only)")
    rsub.add_parser("show", help="where the hooks go now, and whether the server answers")
    rsub.add_parser("off", help="back to the local store (deletes the saved config)")
    rsub.add_parser("flush", help="send session captures kept while offline")
    bkp = sub.add_parser("backup", help="online backup of this store, its shared tier "
                                        "and the server's auth.db (safe while serving)")
    bkp.add_argument("--to", metavar="DIR", help="backup folder (created owner-only)")
    bkp.add_argument("--keep", type=int, default=14,
                     help="copies of each file to keep (default 14; 0 keeps all)")
    bkp.add_argument("--auth-db", help="server credentials file (default: auth.db "
                                       "beside the store, if present)")
    bkp.add_argument("--verify", metavar="FILE",
                     help="report what a backup file holds instead of making one")
    bkp.add_argument("--put-back", metavar="FILE",
                     help="make this backup the store again (--db says which); the files "
                          "there now are moved aside, not deleted. Close your AI apps first")
    upg = sub.add_parser("upgrade", help="install a new FornixDB version, with AI sessions "
                                         "still open: backs up the stores, checks the new "
                                         "version, puts the old one back if it fails")
    upg.add_argument("source", nargs="?",
                     help="a version number (X.Y.Z), a wheel or folder, or an https address "
                          "(default: the newest release on GitHub)")
    upg.add_argument("--check", action="store_true",
                     help="only say whether there is a newer version")
    ssp = sub.add_parser("secrets-scan", help="list memories that look like they "
                                              "hold a password, key or token "
                                              "(masked; changes nothing)")
    ssp.add_argument("--current-only", action="store_true",
                     help="skip superseded rows (default: scan them too — they "
                          "stay recoverable and a push carries them)")
    ssp.add_argument("--json", action="store_true")
    usp = sub.add_parser("usage", help="disk usage of EVERY FornixDB store on this "
                                       "machine (per AI + total)")
    usp.add_argument("--forget", metavar="PATH",
                     help="stop counting the store at PATH toward machine usage "
                          "(backups and throwaway stores register themselves on "
                          "open and inflate the total). Remembered, so re-opening "
                          "the file does not undo it; the file is never touched")
    usp.add_argument("--unforget", metavar="PATH",
                     help="count PATH again; it re-registers on its next open")
    tkp = sub.add_parser("tokens", help="estimated prompt-token footprint of this "
                                        "store's AI integration (cost vs savings)")
    tkp.add_argument("--billed", action="store_true",
                     help="measure the BILLED share instead: token-turns from the "
                          "host's session transcripts (what usage panels attribute), "
                          "not the once-counted context-space footprint")
    tkp.add_argument("--transcripts",
                     help="transcript .jsonl file or directory for --billed "
                          "(default ~/.claude/projects)")
    tkp.add_argument("--since-days", type=_number,
                     help="only transcripts modified in the last N days (--billed)")
    tlp = sub.add_parser("tools", help="list/enable/disable the MCP tools this "
                                       "store advertises (all on by default)")
    tlp.add_argument("action", nargs="?", default="list",
                     choices=["list", "enable", "disable"])
    tlp.add_argument("name", nargs="?", help="tool name for enable/disable")
    tlp.add_argument("--profile", choices=["full", "minimal"],
                     help="full = all tools on; minimal = core only")
    tlp.add_argument("--full", action="store_true",
                     help="show each tool's COMPLETE explanation (not truncated)")
    sub.add_parser("topics", help="list topics with counts")
    sub.add_parser("stats", help="store statistics")

    fdp = sub.add_parser("field",
                         help="L5 debug view: fire the parallel multi-domain field "
                              "on a thought and show every domain's returns, the "
                              "corroboration scores, the clusters, and the settled "
                              "block")
    fdp.add_argument("thought", help="the evolving-thought text to fire the field on")
    fdp.add_argument("--project", help="active project context (default: none)")
    fdp.add_argument("--lit", metavar="IDS",
                     help="comma-separated memory ids already active this episode "
                          "(seeds the neighborhood domain)")

    mg = sub.add_parser("meta-gc",
                        help="collect per-session bookkeeping keys (push/cadence/"
                             "project state) left behind by sessions that ended "
                             "long ago. Dry-run unless --apply. Runs automatically "
                             "when a dream pass opens.")
    mg.add_argument("--apply", action="store_true", help="write the deletions")
    mg.add_argument("--keep-days", type=int, default=META_GC_KEEP_DAYS,
                    metavar="N",
                    help=f"keep keys for sessions that ended within N days "
                         f"(default {META_GC_KEEP_DAYS})")

    fbp = sub.add_parser("field-stats",
                         help="analyze the L5 field log (settle rate, which domains "
                              "light winners, link-vs-topic glue, dissent shadow, "
                              "per-beat cost)")
    fbp.add_argument("--log", help="field log path (default: field_log.jsonl "
                                   "beside the store)")
    fbp.add_argument("--since-days", type=int, metavar="N",
                     help="only beats from the last N days. Without it the "
                          "figures average across config eras that no longer "
                          "exist, so a change's before/after cannot be read")

    fsp = sub.add_parser("floor-stats",
                         help="analyze the floor log (cosine distributions, dial "
                              "activity, and an evidence-based floor recommendation)")
    fsp.add_argument("--log", help="floor log path (default: floor_log.jsonl beside "
                                   "the store)")
    fsp.add_argument("--since-days", type=int, metavar="N",
                     help="only records from the last N days (same reason as "
                          "field-stats: otherwise every past configuration is "
                          "averaged into one verdict)")
    fsp.add_argument("--transcripts", metavar="PATH",
                     help="session-transcript file or dir; when given, the useful/"
                          "noise outcome join uses whether each PUSH was actually "
                          "referenced downstream (usefulness-scan) instead of the "
                          "lifetime-recall_count proxy")
    fsp.add_argument("--channel", default="push", metavar="WHICH",
                     help="push (L3/L4/L5, the default) | pull (L1, explicit "
                          "recall) | all | a comma list such as L1,L3. Push and "
                          "pull have different floors, so read them apart")

    usp = sub.add_parser("usefulness-scan",
                         help="honest push-usefulness from session transcripts: how "
                              "often a proactively-pushed memory was actually "
                              "referenced downstream (cited by #id)")
    usp.add_argument("--transcripts", metavar="PATH",
                     help="a .jsonl transcript or a directory of them "
                          "(default: this store's transcripts_path config, "
                          "else ~/.claude/projects)")
    usp.add_argument("--apply", action="store_true",
                     help="close the loop: write each memory's downstream-reference "
                          "count into the store as a use-credit, so effective_floor "
                          "stops scoring proven-useful pushes as ignored noise "
                          "(idempotent absolute set)")
    usp.add_argument("--since-days", metavar="N", type=int,
                     help="window the scan to sessions that STARTED in the last N "
                          "days (whole sessions only, so attribution never splits "
                          "one) — reads a change's before/after instead of the "
                          "all-history average")

    spp = sub.add_parser("suppress",
                         help="per-memory push suppression: mute memories chronically "
                              "PUSHED but never REFERENCED (push-noise the cosine floor "
                              "can't filter). Never hides from recall/show/timeline.")
    spg = spp.add_mutually_exclusive_group()
    spg.add_argument("--scan", action="store_true",
                     help="scan transcripts and report chronic push-noise (default "
                          "action). Dry-run unless --apply.")
    spg.add_argument("--list", dest="list_", action="store_true",
                     help="list currently-suppressed memories and why")
    spg.add_argument("--undo", metavar="ID", type=int,
                     help="redeem one memory: clear its suppression so it pushes again")
    spp.add_argument("--apply", action="store_true",
                     help="with --scan: write the suppressions (and un-suppress any "
                          "row that has since earned a downstream reference)")
    spp.add_argument("--transcripts", metavar="PATH",
                     help="a .jsonl transcript or a directory of them "
                          "(default: this store's transcripts_path config, "
                          "else ~/.claude/projects)")

    gb = sub.add_parser("gist-backfill",
                        help=f"split LIVE gists over {GIST_MAX_CHARS} chars the way "
                             f"the write path splits new ones — overflow folded into "
                             f"detail, nothing lost. Dry-run unless --apply.")
    gb.add_argument("--apply", action="store_true",
                    help="write the splits and re-embed the changed rows "
                         "(back up the store first — this edits rows in place)")
    gb.add_argument("--limit", type=int,
                    help="only the N longest gists (they carry the most waste)")
    gb.add_argument("--show", type=int, default=15, metavar="N",
                    help="how many proposals to print (default 15)")

    vp = sub.add_parser("value",
                        help="one-shot 'how useful has FornixDB been?': cost (token "
                             "footprint) + reach (vs flat memory) + used (referenced-"
                             "push rate from transcripts)")
    vp.add_argument("--transcripts", metavar="PATH",
                    help="transcript file/dir for the used-signal "
                         "(default: this store's transcripts_path config, "
                         "else ~/.claude/projects; empty string to skip)")
    vp.add_argument("--memory-md", metavar="PATH",
                    help="flat MEMORY.md, to also measure REACH vs the flat memory")
    vp.add_argument("--memory-dir", metavar="PATH",
                    help="flat memory dir (with --memory-md) for the REACH measure")

    rpj = sub.add_parser("reproject",
                         help="re-derive project labels from CONTENT (fixes "
                              "auto-captured memories mislabeled by launch dir / "
                              "single-home cwd). Dry-run by default.")
    rpj.add_argument("--apply", action="store_true",
                     help="write the confident re-projections (records an undo set)")
    rpj.add_argument("--undo", action="store_true",
                     help="restore the labels changed by the last --apply")
    rpj.add_argument("--min-margin", type=_number, default=None,
                     help="confidence threshold (vector: cosine gap, default 0.06; "
                          "keyword: overlap gap, default 1)")
    rpj.add_argument("--suspect", action="append", default=[], metavar="LABEL",
                     help="also reconsider memories carrying this (unreliable) "
                          "label — the launch-dir default the bug stamps, e.g. "
                          "--suspect InventoryApp. Repeatable. By default "
                          "only unscoped (NULL-project) memories are reconsidered.")

    mp = sub.add_parser("import-markdown",
                        help="import Markdown: a doc chunked by heading into "
                             "section memories (default), or --frontmatter for a "
                             "directory of memory files")
    mp.add_argument("path", help="a .md file or a directory of .md files")
    mp.add_argument("--frontmatter", action="store_true",
                    help="treat PATH as a directory of frontmatter memory files "
                         "(name/description/[[wikilinks]]), one file -> one row, "
                         "instead of heading-chunking an arbitrary document")
    mp.add_argument("--project")
    mp.add_argument("--shared", action="store_true",
                    help="write into the machine-level shared tier")

    xp = sub.add_parser("export-markdown",
                        help="export memories to human-readable Markdown (a "
                             "directory of files + a FornixDB.md index, or one "
                             "doc with --document); round-trips with "
                             "`import-markdown --frontmatter`")
    xp.add_argument("out_dir", help="output directory (created if missing)")
    xp.add_argument("--project", help="only memories in this project")
    xp.add_argument("--kind", choices=KINDS, help="only this kind")
    xp.add_argument("--include-superseded", action="store_true",
                    help="also export tombstoned (superseded) memories")
    xp.add_argument("--shared", action="store_true",
                    help="export the machine-level shared tier instead")
    xp.add_argument("--index-name", default="FornixDB.md",
                    help="directory-mode index filename (default FornixDB.md, "
                         "never MEMORY.md)")
    xp.add_argument("--query", help="only memories matching this subject")
    xp.add_argument("--when", help="time phrase, e.g. 'yesterday', 'last week'")
    xp.add_argument("--since", help="ISO lower bound on event_time")
    xp.add_argument("--until", help="ISO upper bound on event_time")
    xp.add_argument("--document", nargs="?", const="", metavar="FILE",
                    help="write ONE human-readable doc instead of a directory "
                         "(optional FILE path, else <out_dir>/FornixDB-export.md)")

    from .answer_guard import READ_VERBS
    for _verb in READ_VERBS:                    # the large-answer guard's reason
        sp = sub.choices.get(_verb)
        if sp is not None:
            sp.add_argument("--large", metavar="WHY",
                            help="send an answer over 50,000 characters to an AI agent "
                                 "anyway, saying why (see `fornixdb errors --large-answers`)")
    args, rest = p.parse_known_args(argv)
    if args.cmd == "registry" and "--json" in rest:   # `registry show NAME --json`
        args.json = True
        rest = [w for w in rest if w != "--json"]
    if rest and args.cmd == "registry" and not any(w.startswith("-") for w in rest):
        args.words = [*args.words, *rest]
        rest = []
    if rest and not (args.cmd == "task" and _task_words(args, rest)):
        p.error("unrecognized arguments: " + " ".join(rest))

    if args.cmd == "store":
        if args.text is not None and args.gist is not None:
            p.error("store takes one gist: quote it, and give it once")
        args.gist = args.text if args.gist is None else args.gist
        if args.gist is None:
            p.error('store needs the gist: fornixdb store --gist "..."')

    if guard is not None:
        guard(args)

    if getattr(args, "hosted", False):
        return _run_hosted(args, sys.argv[1:] if argv is None else list(argv))

    if args.cmd in REMOTE_READ_VERBS or args.cmd in REMOTE_WRITE_VERBS:
        rc = _run_remote(args, sys.argv[1:] if argv is None else list(argv))
        if rc is not None:
            return rc

    if args.cmd == "backup":
        return _backup_cmd(args)

    if args.cmd == "upgrade":
        from . import upgrade
        try:
            return upgrade.run(args.source, db=args.db, check=args.check,
                               say=lambda t: print(t, flush=True))
        except upgrade.UpgradeError as e:
            print(f"upgrade: {e}", file=sys.stderr)
            return 1

    # `configure` is meant to be launched argument-free (the fornix-config
    # wrapper). With no explicit --db, resolve which store to configure from the
    # registry (asking only if there is more than one) BEFORE the no-store guard
    # below — otherwise the guard would short-circuit on the bare default path.
    if args.cmd == "configure":
        resolve_configure_store(args)

    # Never materialize a store as a SIDE EFFECT of falling back to the default
    # path. Only `init` (or an explicit --create) may create the default store;
    # any other command run with no --db / $FORNIXDB_DB and no existing store
    # reports and exits instead of littering ~/.fornixdb with an empty store +
    # registry (decision 2026-06-21 — `doctor`/`config` used to leave strays).
    # An explicit --db / $FORNIXDB_DB path is the caller's choice and still
    # creates on demand, as before.
    if (args.db is None and not os.environ.get(DEFAULT_DB_ENV)
            and args.cmd != "init" and not args.create):
        dpath = default_db_path()
        if not dpath.exists():
            print(f"[warn] no FornixDB store at {dpath}\n"
                  f"       create one with 'fornixdb init', or pass "
                  f"--db <path> / set ${DEFAULT_DB_ENV} / use --create.",
                  file=sys.stderr)
            return 0

    # The timer's run carries a moved sync config and registry on its command
    # line (a system timer has no shell environment). Apply them BEFORE the
    # store opens: opening registers the store, and a late setting would put
    # it in the default registry instead of the owner's.
    if args.cmd == "sync":
        if getattr(args, "config", None):
            os.environ["FORNIXDB_SYNC_CONFIG"] = args.config
        if getattr(args, "registry", None):
            os.environ[REGISTRY_ENV] = args.registry

    stores: list = []
    try:
        store = MemoryStore(db_path=args.db)
        stores = open_stores(store, shared=not args.no_shared)
        if args.cmd in _SYNC_ON_READ:
            # A session that gets no prompts (a monitor woken by background
            # tasks) never fires the prompt hook, so reading memory starts the
            # same due-only background sync. Costs one file check when the
            # store doesn't sync; never waits on the network.
            from .sync import maybe_background
            maybe_background(args.db, store.conn)
        return _dispatch(p, args, store, stores)
    except Exception as e:
        # Still raised — the caller sees exactly what it saw before — but also
        # journaled, because the callers that matter most (background
        # programs, hooks) discard stderr and the exit status (see errlog).
        from . import errlog
        errlog.record(args.db, f"cli {args.cmd}", e)
        raise
    finally:
        # Windows can't unlink an open file (W1, PC install 2026-06-12), so an
        # in-process caller's TemporaryDirectory teardown needs these closed.
        for _, st in stores:
            st.close()


def _print_secrets(rows, note=""):
    print(f"\n--- possible credentials ({len(rows)}) {note} ---")
    for r in rows:
        tag = " (superseded)" if r["superseded"] else ""
        print(f"#{r['id']:<6} {r['date']} {r['project'] or '-'}{tag}")
        for f in r["findings"]:
            print(f"        {f['kind']}: {f['context'][:110]}")


def _backup_cmd(args) -> int:
    from pathlib import Path
    from . import backup as bk
    from .multistore import shared_db_path
    if args.verify:
        if not Path(args.verify).expanduser().is_file():
            print(f"backup: no file at {args.verify}", file=sys.stderr)
            return 2
        info = bk.verify(Path(args.verify))
        for k, v in info.items():
            print(f"{k:10} {v}")
        return 0 if info["integrity"] == "ok" else 1
    if args.put_back:
        db = Path(args.db or os.environ.get(DEFAULT_DB_ENV) or default_db_path()).expanduser()
        try:
            r = bk.put_back(Path(args.put_back), db)
        except bk.PutBackRefused as e:
            print(f"backup: nothing was changed: {e}", file=sys.stderr)
            return 1
        print(f"{db} is the backup now ({r['memories']} memories)")
        if r["missing"]:
            print(f"  warning: the detail of {r['missing']} old memories was in archive files "
                  "that this backup does not hold", file=sys.stderr)
        for p in r["aside"]:
            print(f"  moved aside: {p}")
        if r["aside"]:
            if len({p.parent for p in r["aside"]}) > 1:
                print("  (they belong together: to read them again, give them one folder and one name)")
            print("  delete those when you have checked that everything is there")
        return 0
    if not args.to:
        print("backup: --to DIR is required (or --verify FILE, --put-back FILE)", file=sys.stderr)
        return 2
    db = Path(args.db or os.environ.get(DEFAULT_DB_ENV) or default_db_path()).expanduser()
    if not db.is_file():
        print(f"backup: no store at {db}", file=sys.stderr)
        return 2
    sources = [db]
    if not args.no_shared:
        sources.append(Path(shared_db_path()))
    sources.append(_auth_path(args))
    out = bk.backup(sources, Path(args.to), keep=args.keep)
    for p in out["written"]:
        info = bk.verify(p)
        extra = f", {info['memories']} memories" if "memories" in info else \
            (f", {info['clients']} clients" if "clients" in info else "")
        print(f"wrote {p} ({info['integrity']}{extra})")
        if p in out["missing"]:
            print(f"  warning: the archive files with the detail of {out['missing'][p]} "
                  f"old memories were not found beside the store, so that detail is "
                  f"not in this backup", file=sys.stderr)
    for p in out["pruned"]:
        print(f"removed old {p.name}")
    return 0


def _auth_path(args):
    from pathlib import Path
    if getattr(args, "auth_db", None):
        return Path(args.auth_db).expanduser()
    return Path(args.db or default_db_path()).expanduser().with_name("auth.db")


def _server_cmd(args) -> int:
    import getpass
    from datetime import datetime
    from .auth import AuthStore, totp_uri
    path = _auth_path(args)
    if args.cmd == "serve":
        from .adapters.mcp_http import serve
        if args.timezone:
            os.environ[clock.ENV] = args.timezone
        try:
            clock.zone()
        except clock.ClockError as e:
            print(f"serve: {e}", file=sys.stderr)
            return 2
        return serve(args.db or str(default_db_path()), path, args.host, args.port,
                     tls_cert=args.tls_cert, tls_key=args.tls_key,
                     insecure_lan=args.insecure_lan, trust_proxy=args.trust_proxy,
                     shared=args.with_shared and not args.no_shared)
    auth = AuthStore(path)
    try:
        sc = args.server_cmd
        if sc == "init":
            pw = os.environ.get("FORNIXDB_OWNER_PASSWORD")
            if pw is None:
                pw = getpass.getpass("New owner password (12+ characters): ")
                if pw != getpass.getpass("Again: "):
                    print("passwords differ; nothing changed", file=sys.stderr)
                    return 1
            again = auth.initialized()
            secret = auth.init_owner(pw, args.public_url,
                                     allow_redirects=args.allow_redirect)
            print(f"credentials: {path}")
            print(f"public URL:  {auth.public_url}  (MCP endpoint {auth.public_url}/mcp)")
            print("Add this to your authenticator app (shown once):")
            print(f"  secret: {secret}")
            print(f"  {totp_uri(secret, 'owner')}")
            print("Any earlier authenticator secret no longer works.")
            if again:
                print("Clients that signed in through a browser were signed out: each has "
                      "to sign in again. Known browsers were forgotten too.\nComputers' and "
                      "assistants' own tokens still work: `server revoke NAME` ends one, "
                      "`server lock` stops them all.")
        elif sc == "token":
            out = Path(args.out).expanduser() if args.out else None
            if out is not None and out.exists():
                print(f"token: {out} already exists; pick a new file", file=sys.stderr)
                return 1
            try:
                cid, tok = auth.create_static(args.name, args.scope,
                                              assistant=args.assistant)
            except ValueError as e:
                print(f"token: {e}", file=sys.stderr)
                return 1
            print(f"client {cid} ({args.name}), scope: {args.scope}"
                  + (", an assistant's token" if args.assistant else ""))
            if out is not None:
                # created owner-only;
                # the token is never printed, so it can't reach a transcript
                out.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(tok + "\n")
                from .db import _restrict_to_owner_path
                _restrict_to_owner_path(out)      # Windows: mode bits aren't an ACL
                print(f"token written to {out} (not shown)")
            else:
                # the token appears on this ONE line only, so one redaction
                # covers it; the hint below names it, never repeats it
                print(f"token (shown once): {tok}")
            print(f"use: claude mcp add --transport http fornixdb {auth.public_url}/mcp "
                  '--header "Authorization: Bearer <the token>"')
        elif sc == "redirects":
            try:
                allow = auth.set_redirect_allow(args.add, args.remove) \
                    if (args.add or args.remove) else auth.redirect_allow()
            except ValueError as e:
                print(f"redirects: {e}", file=sys.stderr)
                return 1
            print("allowed redirect URIs (plus any loopback http address):")
            for u in allow:
                print(f"  {u}")
        elif sc == "clients":
            def when(t):
                return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") if t else "-"
            rows = auth.clients()
            if not rows:
                print("(no clients)")
            for c in rows:
                state = ("revoked " + when(c["revoked"]) if c["revoked"]
                         else "approved" if c["approved"] else "registered, not approved")
                print(f"{c['client_id']:<28} {c['display_name'] or c['client_name'] or '-':<20} "
                      f"{'assistant' if c['assistant'] else c['kind']:<9} {state:<26} last {when(c['last_seen'])} "
                      f"{c['last_ip'] or ''} calls {c['calls']}")
        elif sc == "revoke":
            c = auth.find_client(args.client)
            if not c:
                print(f"no single client matches {args.client!r}", file=sys.stderr)
                return 1
            auth.revoke_client(c["client_id"])
            print(f"revoked {c['client_id']} ({c['display_name'] or c['client_name']}); "
                  "its tokens stop working now")
        elif sc == "introduce":
            try:
                code = auth.introduce(args.name)
            except ValueError as e:
                print(f"introduce: {e}", file=sys.stderr)
                return 1
            print(f"code for {args.name.strip()}: {code}")
            print("Works once, for 10 minutes. Send the assistant this, in its own chat:")
            print(f"  Use the FornixDB introduce tool with the code {code}")
            if not auth.introduced_only():
                print("Notes are delivered from every connected assistant. To deliver them only "
                      "from those you introduced: `server senders --introduced-only`")
        elif sc == "senders":
            def when(t):
                return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") if t else "-"
            if args.end:
                n = auth.end_sender(args.end)
                print(f"ended {args.end}" if n else f"no active sender {args.end!r}")
                return 0 if n else 1
            if args.accept_any or args.introduced_only:
                auth.set_introduced_only(args.introduced_only)
            print("notes are delivered from: " + (
                "senders you introduced, only" if auth.introduced_only() else
                "every connected assistant, unless a computer reports the save as its own"))
            if args.introduced_only and not any(r["state"] == "active" for r in auth.senders()):
                print("  nobody is introduced yet: `server introduce NAME`")
            own = [c["display_name"] for c in auth.clients()
                   if c["assistant"] and not c["revoked"]]
            if own:
                print("and from assistants with their own token: " + ", ".join(own)
                      + "  (`server revoke NAME` stops one)")
            for r in auth.senders():
                print(f"{r['name']:<20} {r['state']:<9} introduced {when(r['created'])}  "
                      f"last used {when(r['last_used'])}  notes {r['notes']}")
                if r["conflicts"]:
                    print(f"  WARNING: {r['conflicts']} note(s) held: a computer's session used "
                          f"this sender's pass, last {when(r['last_conflict'])}. If that wasn't "
                          f"expected: `server senders --end \"{r['name']}\"` and introduce it "
                          "again")
        elif sc in ("lock", "unlock"):
            auth.set_locked(sc == "lock")
            print("locked: every token is refused" if sc == "lock" else "unlocked")
        elif sc == "status":
            live = sum(1 for c in auth.clients() if c["approved"] and not c["revoked"])
            print(f"credentials: {path}  ({'set up' if auth.initialized() else 'NOT set up'})")
            print(f"public URL:  {auth.public_url or '-'}")
            print(f"locked:      {'yes' if auth.locked() else 'no'}")
            print(f"clients:     {live} active")
            ls = auth.login_status()
            print(f"logins:      {ls['refused_24h']} refused in 24h, "
                  f"{len(ls['held'])} source(s) held"
                  + (", GLOBAL BREAKER TRIPPED" if ls["global_tripped"] else "")
                  + f"; {ls['devices']} known device(s), "
                  f"{len(ls['trusted'])} trusted source(s)  (`server logins`)")
        elif sc == "logins":
            if args.clear:
                try:
                    n = auth.clear_login_holds(args.ip)
                except ValueError as e:
                    print(str(e), file=sys.stderr)
                    return 1
                print(f"lifted {n} hold(s)" + ("" if args.ip else
                                              "; global breaker reset"))
                return 0
            if args.ip:
                print("--ip goes with --clear", file=sys.stderr)
                return 2
            def when(t):
                return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S") if t else "-"
            ls = auth.login_status(recent=args.n)
            print(f"global breaker: {'TRIPPED' if ls['global_tripped'] else 'ok'} "
                  f"({ls['global_fails']} wrong logins from {ls['global_sources']} "
                  f"source(s) in the last hour)")
            print(f"held now: {len(ls['held']) or 'none'}")
            for h in ls["held"]:
                print(f"  {h['key']:<34} until {when(h['locked_until'])}  "
                      f"(hold #{h['strikes']})")
            print(f"refused in 24h: {ls['refused_24h']}")
            for r in ls["recent"]:
                print(f"  {when(r['t'])}  {r['ip'] or '-':<40} {r['reason']}")
            print(f"known devices: {ls['devices']}   trusted: "
                  f"{', '.join(ls['trusted']) or 'none'}")
        elif sc == "devices":
            if args.revoke:
                n = auth.revoke_device(None if args.revoke == "all" else args.revoke)
                print(f"revoked {n} device(s)")
                return 0 if n else 1
            def when(t):
                return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") if t else "-"
            rows = auth.devices()
            if not rows:
                print("(no known devices: one is added at each owner login "
                      "from a new browser)")
            for d in rows:
                print(f"{d['device_id']:<14} since {when(d['created'])}  last "
                      f"{when(d['last_used'])} {d['last_ip'] or ''}  "
                      f"expires {when(d['expires'])}")
        elif sc == "trust":
            cur = set(auth.trusted_sources())
            try:
                import ipaddress
                rm = {str(ipaddress.ip_network(n.strip(), strict=False)) for n in args.remove}
                cur = auth.set_trusted_sources(sorted((cur | set(args.add)) - rm)) \
                    if (args.add or args.remove) else sorted(cur)
            except ValueError as e:
                print(f"trust: {e}", file=sys.stderr)
                return 1
            print("trusted: " + (", ".join(cur) or "none"))
        return 0
    finally:
        auth.close()


_SYNC_MODE_TEXT = {
    "push": "push only: memories go up, only corrections come back "
            "(`recall --hosted` asks the server)",
    "both": "two-way: every memory on the server is copied here too",
}


_OLD_ORIGINS = ("this server is older than checked inboxes: no new notes, and no "
                "replacements written elsewhere, come here until it is upgraded")


def _inbox_text(box: dict | None, auto: bool) -> str:
    if box is None:
        return ("inbox: on, its topic shows here after the first sync" if auto
                else "inbox: off")
    if box.get("direct"):
        return (f"inbox: notes your connected assistants leave for this computer "
                f"({' or '.join(box['topics'])}) come here too")
    return ("inbox: new memories with topic " + " or ".join(box["topics"])
            + (" from " + " or ".join(box["from"]) if box["from"] else " from anyone")
            + " come here too")


def _server_aware_ref(stores, ref: str):
    """resolve_ref, plus the server's numbers: 'server:812' / 's812', or a
    plain number that only exists here under the id sync gave it.
    Returns (store, ref, note-or-None)."""
    target, inner = resolve_ref(stores, ref)
    if target is not stores[0][1]:
        return target, inner, None
    from .sync import resolve_server_ref
    try:
        inner, note = resolve_server_ref(target.conn, inner)
    except Exception:
        note = None
    return target, inner, note


def _project_hint(stores, project) -> None:
    """An answer kept to a project no store knows is empty for that reason, not
    because nothing is stored: say so (stderr, so the answer stays as it was)."""
    if not project:
        return
    from difflib import get_close_matches
    from .context import _norm, _stored_label_counts, project_equivalents
    try:
        known = {}
        for _, s in stores:
            labels = [lab for lab, _n in _stored_label_counts(s)]
            if set(labels) & set(project_equivalents(s, project)):
                return
            known.update({_norm(lab): lab for lab in labels})
    except Exception:
        return                          # a hint must never break the command
    near = [known[k] for k in get_close_matches(_norm(project), list(known), n=3, cutoff=0.6)]
    print(f"no memory here belongs to a project '{one_line(project, 60)}'"
          + (f"; similar: {', '.join(one_line(n, 60) for n in near)}" if near else "")
          + " (`fornixdb projects` lists them)", file=sys.stderr)


def _mem_id(store, ref: str) -> int:
    """The id behind an id or a name, for the verbs that change `store` itself.
    ValueError says why there is none."""
    ref = str(ref).strip().lstrip("#")
    if ref.isdecimal():
        i = int(ref) if len(ref) < 19 else -1           # longer: no id SQLite can hold
        if store.conn.execute("SELECT 1 FROM memory WHERE id = ?", (i,)).fetchone() is None:
            raise ValueError(f"no memory #{one_line(ref, 24)} in this store")
        return i
    if ref.startswith("shared:"):
        raise ValueError(f"{ref} is in the shared tier, and this command changes only "
                         "this agent's own store")
    row = store.by_name(ref)
    if row is None:
        raise ValueError(f"no memory is named '{one_line(ref, 60)}' in this store")
    return row["id"]


def _replaced_ids(target, args) -> list[int]:
    """`store --supersedes`: checked before anything is stored, so that a wrong
    number never leaves the new memory beside the old one."""
    out = []
    for ref in args.supersedes:
        if args.shared:
            ref = ref.strip().lstrip("#").removeprefix("shared:")
        i = _mem_id(target, ref)
        row = target.conn.execute("SELECT superseded_time, superseded_by FROM memory "
                                  "WHERE id = ?", (i,)).fetchone()
        if row["superseded_time"] is not None:
            raise ValueError(f"#{i} is already retired" + (
                f" (replaced by #{row['superseded_by']}: name that one)"
                if row["superseded_by"] else ""))
        if i not in out:
            out.append(i)
    return out


def _miss(target, stores, args, verb: str, extra: list) -> int:
    """`show`/`lineage` found nothing here. A store that syncs keeps only this
    computer's memories (push-only), so ask the server, briefly, and say
    plainly that the answer came from there. Offline: the hint as before."""
    if getattr(args, "local", False) or target is not stores[0][1]:
        _no_memory(target, args.ref)
        return 1
    from . import sync as sy
    got = sy.hosted_read(target.conn, verb, args.ref, extra)
    if got is None:                       # this store doesn't sync
        _no_memory(target, args.ref)
        return 1
    if "error" in got:
        _no_memory(target, args.ref)
        print(f"  (asked {got['url']} too, but it didn't answer: {got['error']})",
              file=sys.stderr)
        return 1
    if got["rc"] == 3 and got.get("stderr", "").strip():
        sys.stderr.write(got["stderr"])        # too large to send, not missing
        return 3
    if got["rc"] or not got["stdout"].strip():
        print(f"no memory: {args.ref} (not in this store, and not on "
              f"{got['url']} either)", file=sys.stderr)
        return 1
    print(f"note: {args.ref} is not in this store; this is the server's "
          f"({got['url']}):", file=sys.stderr)
    sys.stdout.write(got["stdout"])
    if verb == "show" and not args.json:
        topic = sy.addressed_here(target.conn, got["stdout"])
        if topic:
            path = Path(args.db or default_db_path()).expanduser()
            started = sy.spawn_background(path, target.conn)
            print(f"note: it is addressed to this computer ({topic}); "
                  + ("a sync is fetching it now" if started else
                     "`fornixdb sync` fetches it now"), file=sys.stderr)
    return 0


def _no_memory(target, ref: str) -> None:
    print(f"no memory: {ref}", file=sys.stderr)
    try:
        from .sync import miss_hint
        hint = miss_hint(target.conn, ref)
    except Exception:
        hint = None
    if hint:
        print(f"  {hint}", file=sys.stderr)


def _run_hosted(args, argv: list) -> int:
    """`recall --hosted` and friends: run the read on the server this store
    syncs with (or the remote-mode server), with the token already saved."""
    from . import remote as rm
    from . import sync as sy
    path = Path(args.db or default_db_path()).expanduser()
    try:
        cfg = sy.load(path)
        rc = (rm.RemoteClient(cfg["url"], cfg["token"], ca_file=cfg.get("ca_file"),
                              insecure_lan=bool(cfg.get("insecure_lan")))
              if cfg else rm.remote_config())
        if rc is None:
            print(f"--hosted: {path} has no server: `fornixdb sync set --to URL` first",
                  file=sys.stderr)
            return 2
        from .answer_guard import drop_large
        argv = [a for a in drop_large(_remote_argv(argv)) if a != "--hosted"]
        out = rc.hook("/cli", {"argv": argv, "cwd": os.getcwd()}, timeout=60)
    except (rm.RemoteError, OSError, ValueError) as e:
        print(f"--hosted: {e}", file=sys.stderr)
        return 1
    sys.stdout.write(out.get("stdout", ""))
    sys.stderr.write(out.get("stderr", ""))
    return int(out.get("rc") or 0)


def _task_words(args, rest: list) -> bool:
    """Words after an option (`task add NAME --title T "a step"`), which argparse
    leaves over. Put them where they belong; False when they belong nowhere."""
    if any(w.startswith("-") for w in rest):
        return False
    rest = list(rest)
    if args.action is None:
        if rest[0] not in ("list", "show", "add", "done", "reopen", "close"):
            return False
        args.action = rest.pop(0)
    if args.name is None and rest:
        args.name = rest.pop(0)
    args.step = [*args.step, *rest]
    return True


def _task_cmd(args, store) -> int:
    from . import tasks
    try:
        return _task_run(args, store)
    except (tasks.TaskError, FrozenStoreError) as e:
        read = args.action in (None, "list", "show")
        print(str(e) if read else f"not changed: {e}", file=sys.stderr)
        return 1


def _task_run(args, store) -> int:
    from . import tasks
    args.action = args.action or "list"
    here = REMOTE_WRITER.get() is not None          # this IS the server's copy
    if args.action in ("list", "show"):
        if args.action == "show" and not args.name:
            print("which task? `task show NAME`", file=sys.stderr)
            return 2
        v = tasks.view(store, task=args.name, finished=args.all, here=here)
        rows = tasks.for_project(store, v["tasks"], None if args.name else args.project,
                                 loose=False)
        if args.json:
            print(json.dumps({**v, "tasks": rows}, indent=2))
            return 0
        for t in rows:
            print("\n".join(tasks.describe(t)))
        if not rows:
            print(f"no task named '{args.name}'" if args.name else "no open shared tasks")
        if v.get("more"):
            print("...and more: use --project or `task show NAME`")
        for ln in tasks.problems(v):
            print(ln, file=sys.stderr)
        tasks.shown_refusals(store.conn, v["refused"])
        return 1 if args.name and not rows else 0
    if not args.name:
        print(f"which task? `task {args.action} NAME`", file=sys.stderr)
        return 2
    c = {"op": args.action, "task": args.name, "title": args.title, "note": args.note}
    if args.action == "add":
        c["steps"] = args.step
        c["project"] = args.project
        if args.project is None:
            from .context import project_for_write
            c["project"] = project_for_write(store, None, cwd=REMOTE_CWD.get())[0]
    elif args.action == "close" and args.step:
        print("`close` ends the whole task; for one step use `task done NAME STEP`",
              file=sys.stderr)
        return 2
    else:
        c["step"] = " ".join(args.step)
    session = REMOTE_SESSION.get() if here else tasks.session_id()
    r = tasks.change(store, c, by=REMOTE_WRITER.get(), session=session, here=here)
    if args.json:
        print(json.dumps(r, indent=2))
        return 0
    print(r["said"] + (f": {r['waiting']}. It is sent as soon as the server answers"
                       if r["waiting"] else ""))
    if r["task"]:
        print("\n".join(tasks.describe(r["task"])))
    return 0


_REG_ACTIONS = ("map", "here", "list", "show", "add", "set", "address", "seen", "record",
                "confirm", "admit", "retire", "rename", "capability", "conflicts", "settle",
                "decline", "start", "release", "stop", "wanted", "starting", "not-now",
                "remove-rule", "goal")
_REG_WRITES = ("add", "set", "address", "seen", "record", "confirm", "admit", "retire",
               "rename", "capability", "settle", "decline", "start", "release", "stop",
               "starting", "not-now", "remove-rule", "goal")
# words a plain need may begin with ("start a build"): actions only when a
# member's name follows (`wanted`: when nothing does)
_REG_NEED_WORDS = ("start", "release", "stop", "wanted")


def _registry_writes(action, words: list) -> bool:
    """Does it change the registry? `goal` alone, `goal list`, `goal show ...` and
    `goal` with one handle only read."""
    from .registry_goal import is_handle
    if action == "goal" and (not words or words[0].lower() == "show" or (
            len(words) == 1 and (is_handle(words[0]) or words[0].lower() == "list"))):
        return False
    return action in _REG_WRITES


def _registry_action(words: list, conn) -> str | None:
    if not words or words[0] not in _REG_ACTIONS:
        return None
    w = words[0]
    if w not in _REG_NEED_WORDS:
        return w
    if w == "wanted":
        return w if len(words) == 1 else None
    if len(words) < 2:
        return w                    # "which member?" is the better answer
    from . import capability as cap
    try:
        return w if cap.has_registry(conn) and cap._pid(conn, words[1]) is not None else None
    except cap.RegistryError:
        return None


def _registry_by(args, store) -> str:
    from .tasks import session_id
    return args.by or session_writer(store, session_id())


def session_writer(store, sid: str | None) -> str:
    """The name a session writes to the registry under. The message hook asks
    here too, so it and the commands agree whose goal is open."""
    label = REMOTE_WRITER.get() or _agent_label(store)
    return f"{label} session {sid[:8]}" if sid else label


def _registry_fields(args) -> dict:
    f = {"kind": args.kind, "nature": args.nature, "purpose": args.purpose,
         "effect": args.effect, "effect_note": args.effect_note, "data_goes": args.data,
         "rules": args.rule, "via": args.via, "needs_ok": args.needs_ok,
         "good_at": args.good_at, "poor_at": args.poor_at, "examples": args.example,
         "check_how": args.check, "describe_at": args.describe_at, "model": args.model,
         "model_version": args.model_version, "capabilities": args.capability,
         "super": args.super, "run": args.run, "start_how": args.start,
         "stop_how": args.stop, "keeper": args.keeper}
    if args.place is not None:
        f["location"] = [x for x in args.place if x.strip()]
    return {k: v for k, v in f.items() if v is not None}


def _registry_pointer(stores, query: str) -> None:
    """A recall that names registry members says the registry has them now.
    Never lets the registry break a recall."""
    try:
        from . import capability as cap
        line = cap.recall_pointer(cap.registry_store(stores).conn, query)
    except Exception:
        return
    if line:                  # beside the rows, never among them (as hosted_hint)
        print(line, file=sys.stderr)


def _cut_note(cap, given: dict, p: dict) -> str:
    cut = cap.cut_fields(given, p)
    return (f"; cut to fit, so check it with `registry show {p['name']}`: "
            + ", ".join(cut)) if cut else ""


def _registry_admit(cap, conn, name: str, send=None, fresh=None) -> int:
    """Admission, on the owner's terminal: which limit lines are the owner's
    own, one new line if they want, then yes. Only this makes a rule. The
    waiting change shown goes with the yes: the server admits only that one."""
    if fresh:
        stale = fresh()
        if stale:
            print(stale)
    p = cap.get(conn, name)
    seen = (p.get("pending") or {}).get("changes")
    shown = cap.shown_of(p) if p["status"] == "proposed" else None
    print("\n".join(cap.show_lines(p)))
    items = [i for i in cap.rule_items(p) if i["as"] != "root"]
    # the waiting change's lines go in with the yes: ask about them too
    root = {i["text"].lower() for i in cap.rule_items(p) if i["as"] == "root"}
    asked = {i["text"].lower() for i in items}
    for i in cap.rule_items({"rules": (seen or {}).get("rules") or []}):
        if i["text"].lower() not in root | asked:
            items.append(i)
            asked.add(i["text"].lower())
    own = []
    if items:
        print("\nOnly a line you say is your own becomes a rule. The others stay as they are.")
    for i in items:
        ans = input(f"  {cap.rule_line(i)}\n  Is this your own rule? [y/N]: ").strip().lower()
        if ans in ("y", "yes"):
            own.append(i["text"])
    if root:
        print(f"To take one of your rules off: `registry remove-rule {p['name']}`")
    extra = input("A rule of your own to add (one line, Enter for none): ").strip()
    if input(f"\nAdmit {p['name']} with these limits? Type yes: ").strip().lower() != "yes":
        print("not admitted")
        return 1
    c = {"op": "admit", "name": name, "own": own, "add": [extra] if extra else [],
         "seen": seen, "shown": shown}
    p, note = send(c, "owner") if send else (cap.confirm(conn, name, by="owner", own=own,
                                                         add=c["add"], shown=shown), None)
    if note and note.startswith("the server refused"):
        print(f"not admitted: {note}", file=sys.stderr)
        return 1
    print(f"admitted {p['name']}" + (f"; {len(own) + bool(extra)} rule(s) of yours"
                                     if own or extra else ""))
    if note:
        print(note, file=sys.stderr)
    return 0


def _registry_decline(cap, conn, name: str, send=None, fresh=None) -> int:
    """The owner turns down the change waiting on a member, on a terminal,
    after seeing it in full. The server declines only the change shown."""
    if fresh:
        stale = fresh()
        if stale:
            print(stale)
    p = cap.get(conn, name)
    pe = p.get("pending")
    if not pe:
        print(f"no change is waiting on {p['name']}")
        return 1
    print("\n".join(cap._pending_lines(pe, full=True)))
    if input(f"\nDecline this change to {p['name']}? Nothing of it is applied. "
             "Type yes: ").strip().lower() != "yes":
        print("not declined: the change still waits")
        return 1
    c = {"op": "decline", "name": name, "seen": pe["changes"]}
    p, note = send(c, "owner") if send else (cap.decline(conn, name, by="owner"), None)
    if note and note.startswith("the server refused"):
        print(f"not declined: {note}", file=sys.stderr)
        return 1
    if note:                                # offline: it waits to be sent
        print(f"declined the change to {p['name']} on this computer; the server "
              f"decides when it answers ({note})")
        return 0
    print(f"declined the change to {p['name']}")
    return 0


def _registry_remove_rule(cap, conn, name: str, send=None, fresh=None) -> int:
    """The owner takes limit lines off a member, on a terminal: each is shown
    with who wrote it, and nothing goes without a yes."""
    if fresh:
        stale = fresh()
        if stale:
            print(stale)
    p = cap.get(conn, name)
    items = cap.rule_items(p)
    if not items and not p.get("needs_ok"):
        print(f"{p['name']} has no limit lines to remove")
        return 1
    print(f"Limit lines on {p['name']}. Enter keeps a line.")
    ask = lambda line: input(f"  {line}\n  Remove it? [y/N]: ").strip().lower() in ("y", "yes")
    gone = [i["text"] for i in items if ask(cap.rule_line(i))]
    ok = bool(p.get("needs_ok")) and ask("needs the owner's OK first")
    n = len(gone) + ok
    if not n:
        print("nothing removed")
        return 1
    if input(f"\nRemove {n} line(s) from {p['name']}? Type yes: ").strip().lower() != "yes":
        print("nothing removed")
        return 1
    c = {"op": "remove_rule", "name": name, "rules": gone, "needs_ok": ok}
    _, note = send(c, "owner") if send else (cap.remove_rule(
        conn, name, gone, needs_ok=ok, by="owner"), None)
    if note and note.startswith("the server refused"):
        print(f"not removed: {note}", file=sys.stderr)
        return 1
    print(f"removed {n} line(s) from {p['name']}")
    if note:
        print(note, file=sys.stderr)
    return 0


def _owner_terminal(action: str) -> bool:
    from .tasks import session_id
    if _on_terminal() and not session_id():
        return True
    print(f"registry {action} is the owner's, and asks on a terminal: run it in "
          "your own Terminal window. (A guard against mistakes, not a lock: "
          "nothing here proves who is typing.)", file=sys.stderr)
    return False


def _registry_admit_all(cap, conn, action: str, send=None, fresh=None) -> int:
    """`registry admit --all`: every proposed member on one screen, one yes.
    No limit line becomes the owner's rule this way."""
    if not _owner_terminal(f"{action} --all"):
        return 2
    stale = fresh and fresh()
    if stale:
        print(stale)
    plan = cap.admit_all_plan(conn)
    waiting = plan["waiting"]
    note = (f"{len(waiting)} member(s) have changes waiting ({', '.join(waiting)}): "
            "admit --all does not apply them; admit each by name to see and apply its "
            "change, or `registry decline NAME` to turn it down." if waiting else "")
    if not plan["proposed"]:
        print("nothing proposed: every member is already admitted"
              + (f". {note}" if note else ""))
        return 0
    print("\n".join(cap.admit_all_lines(plan)))
    print("\nSuggested limits stay suggestions; none becomes your rule. To make a line "
          "your rule, admit that member by name.")
    if note:
        print(note)
    n = len(plan["proposed"])
    if input(f"\nAdmit these {n} members? Type yes: ").strip().lower() != "yes":
        print("none admitted")
        return 1
    c = {"op": "admit_all", "names": [p["name"] for p in plan["proposed"]],
         "shown": {p["name"]: cap.shown_of(p) for p in plan["proposed"]}}
    res, note = send(c, "owner") if send else (cap.confirm_all(
        conn, c["names"], by="owner", shown=c["shown"]), None)
    print(f"admitted {len(res['admitted'])} members")
    if note:
        print(note, file=sys.stderr)
    for name, err in res["failed"]:
        print(f"  not admitted: {name}: {err}", file=sys.stderr)
    return 0 if not res["failed"] else 1


def _registry_ready(conn, cfg, action, here_comp, stores) -> str | None:
    """Before a read: bring this computer's copy, and up and down, up to date
    (registry_sync.ready). Returns the line that says the copy is old, if any."""
    from . import registry_sync as rs
    look = action in (None, "map", "here", "show", "start", "stop", "release", "wanted",
                      "starting", "not-now")
    fetch = look or action in ("list", "conflicts", "settle", "goal")
    return rs.ready(conn, cfg, here=here_comp, stores=[st.conn for _, st in stores],
                    look=look, fetch=fetch)


def _registry_brief_line(store) -> str | None:
    """`brief`: one line while things wait for the owner in the registry, and
    one for a member whose own entry says too little to be found by.
    Reads this computer's copy as it is (no fetch); never breaks a brief."""
    try:
        from . import capability as cap
        from . import registry_run as rr
        conn, mine = cap.open_registry(store.conn)
        if conn is None:
            return None
        try:
            from .tasks import session_id
            lines = [rr.brief_line(conn, cap.this_computer(conn, store.conn)),
                     rr.own_profile_line(conn, session_id())]
            return "\n".join(x for x in lines if x) or None
        finally:
            if mine:
                conn.close()
    except Exception:
        return None


def _registry_me(cap, conn, stores):
    """The member this session is, or None."""
    from .tasks import session_id
    try:
        comp = cap.this_computer(conn, *(st.conn for _, st in stores))
        return session_member(cap, conn, comp, session_id(), os.getcwd())
    except Exception:
        return None


def session_member(cap, conn, comp: str, sid: str | None, cwd: str | None):
    """The member session `sid` is on this computer, or None (see session_writer)."""
    from .adapters.claude_code_sessions import session_facts
    return cap.here(conn, session_facts(sid, cwd, comp), sid).get("member")


def _on_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


LONG_LIST_SHOWN = 10


def _print_some(rows: list[dict], line) -> None:
    """The first few of a list that can run to thousands on a large store,
    where the rest of the report would scroll away."""
    for r in rows[:LONG_LIST_SHOWN]:
        print(f"#{r['id']:<5} {line(r)}")
    if len(rows) > LONG_LIST_SHOWN:
        print(f"      … and {len(rows) - LONG_LIST_SHOWN} more (--json lists them all)")


def _typed_by_owner(args) -> bool:
    """Typed by a person on a terminal, not run by a session."""
    from .tasks import session_id
    return _on_terminal() and not args.by and not session_id()


def _registry_my_goal(args, conn, by, by_uid, here, *, current=True):
    """The caller's goal, as itself or, typed on a terminal, as the owner.
    `current`: only one that takes new parts, not one left open."""
    from . import registry_goal as rg
    look = rg.current if current else rg.mine
    return look(conn, by=by, by_uid=by_uid, here=here) or (
        look(conn, by="owner", here=here) if _typed_by_owner(args) else None)


def _registry_goal_owner(args, goal) -> str | None:
    """"owner" when a part is typed for a goal the owner opened on a terminal:
    only a goal's own arranger files parts under it."""
    mine = goal and _typed_by_owner(args) and not goal["by_uid"] \
        and (goal["by"] == "owner" or goal["by"].startswith("owner ["))
    return "owner" if mine else None


def _registry_goal_cmd(args, cap, conn, words, by, send, here, stores, embedder=None) -> int:
    """`registry goal`: what several members were used for, and how it went."""
    from . import registry_goal as rg
    me = _registry_me(cap, conn, stores)
    by_uid, who = me["uid"] if me else None, None
    if _typed_by_owner(args):
        by_uid, who = None, "owner"
    own = _registry_my_goal(args, conn, by, by_uid, here, current=False)
    first = words[0].lower() if words else ""
    if args.outcome:
        raise cap.RegistryError("a goal's result is said as a word: `registry goal "
                                f"{args.outcome} \"what happened\"`")
    if first == "show":
        words = words[1:]
        first = words[0].lower() if words else ""
        if words and not (len(words) == 1 and rg.is_handle(first)):
            raise cap.RegistryError("`registry goal show g3f9c1` shows one goal, `registry goal` "
                                    "the latest. To write down a new one: "
                                    "`registry goal open \"GOAL\"`")
    elif first == "list" and len(words) == 1:
        words = []
    if not words:
        if args.with_:
            raise cap.RegistryError("say how it went and the goal: `registry goal done \"GOAL\" "
                                    "--with NAME=\"its part\"`")
        print(json.dumps({"yours": own, "latest": rg.latest(conn)}, indent=2, default=str)
              if args.json else "\n".join(rg.goal_lines(conn, own)))
        return 0
    kw = {"members": args.with_, "note": args.note, "check": args.check}
    if first == "open":
        c = rg.change_for(conn, own, text=" ".join(words[1:]), opening=True, **kw)
    elif first in rg.RESULTS:
        c = rg.change_for(conn, own, res=first, text=" ".join(words[1:]), **kw)
    elif rg.is_handle(first) and (len(words) == 1 or words[1].lower() in rg.RESULTS):
        g = rg.find_handle(conn, first)
        if len(words) == 1:
            print(json.dumps({**g, "parts": rg.parts(conn, g["uid"])}, indent=2, default=str)
                  if args.json else "\n".join([*rg.case_lines(conn, g), rg.ACCOUNT]))
            return 0
        c = rg.change_for(conn, own, which=first, res=words[1], text=" ".join(words[2:]), **kw)
        if who:
            print("\n".join(rg.case_lines(conn, g)))
            if input("Say this as the owner? Type yes: ").strip().lower() != "yes":
                print("nothing was added")
                return 1
            c["op"] = "owner_verdict"
    else:
        c = rg.change_for(conn, own, text=" ".join(words), **kw)
    g, note = send({**c, "by_uid": by_uid}, who)
    if note and note.startswith("the server refused"):
        print(f"registry goal: not kept: {note}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(g, indent=2, default=str))
    else:
        print("\n".join(rg.answer(conn, g, by=who or by, by_uid=by_uid, here=here,
                                  embedder=embedder)))
    if note:
        print(note, file=sys.stderr)
    return 0


def _registry_run_cmd(args, cap, conn, action, name, more, by, send, here_comp,
                      server_copy, stores) -> int:
    """start, stop, release (any agent); starting, not-now (whoever starts members
    on this computer). The registry starts and stops nothing itself."""
    from . import registry_run as rr
    why = " ".join(more) or args.note
    p = cap.get(conn, name)
    if action in ("starting", "not-now"):
        if server_copy:
            print(f"registry {action}: say it on {rr._home(p) or 'its computer'} itself",
                  file=sys.stderr)
            return 2
        if action == "starting":
            res = rr.starting(conn, name, by=by, here=here_comp)
            print(f"you are starting {res['name']} now (for {res['for']}). Carry out its start "
                  f"line:\n  {res['start']}")
            return 0
        rr.not_now(conn, name, by=by, why=why or "", here=here_comp)
        print(f"noted: not now for {p['name']}" + (f" ({why})" if why else "")
              + ". It stays wanted; nothing counts against it.")
        return 0
    me = _registry_me(cap, conn, stores)
    by_uid = me["uid"] if me else None
    if action == "stop":
        who = "owner" if _typed_by_owner(args) else None
        res, note = send({"op": "hold", "name": name, "why": why}, who)
        print("\n".join(rr.hold_answer(conn, name, here=here_comp,
                                        already=bool(res.get("already")))))
        if note:
            print(note, file=sys.stderr)
        return 0
    goal = _registry_my_goal(args, conn, by, by_uid, here_comp)
    if action == "release":
        # what the owner asked for on a terminal is the owner's to release there
        who = "owner" if _typed_by_owner(args) and not rr.has_use(
            conn, p, by=by, by_uid=by_uid, here=here_comp) and rr.has_use(
            conn, p, by="owner", by_uid=None, here=here_comp) else None
        outcome = args.outcome
        if not outcome and more and len(more) <= 2 and more[0].lower() in cap.OUTCOMES:
            outcome, why = more[0], " ".join(more[1:]) or args.note     # said without the flag
        if not outcome and (args.rule_cited or args.memory):
            print(f"registry release: --rule-cited and --memory go with --outcome; {p['name']} "
                  "was not released", file=sys.stderr)
            return 2
        ok, lines, note = rr.let_go(
            conn, lambda c: send(c, who), name, by=who or by, by_uid=None if who else by_uid,
            here=here_comp, outcome=outcome, note=why or None,
            goal=goal["uid"] if goal else None,
            rule_cited=args.rule_cited, memory_id=args.memory)
        print("\n".join(lines), file=sys.stdout if ok else sys.stderr)
        if note:
            print(note, file=sys.stderr)
        return 0 if ok else 1
    # start
    if p["status"] != "confirmed":
        print(f"registry: {p['name']} is not admitted: only admitted members are started",
              file=sys.stderr)
        return 2
    if not p.get("start_how"):
        reach = rr._reach(p)
        print(f"registry: {p['name']} has no start line: nobody can start it from the registry"
              + (f". Reach: {reach}" if reach else ""), file=sys.stderr)
        return 2
    s = rr.status(rr.View(conn, here_comp), p)
    who = None
    if s["kind"] in ("held", "gave-up"):
        if _typed_by_owner(args):
            print(f"{p['name']}: {s['clause']}.")
            if input("Start it anyway? Type yes: ").strip().lower() != "yes":
                print("left as it is")
                return 1
            _, note = send({"op": "lift", "name": name}, "owner")
            if note:
                print(note, file=sys.stderr)
            if note and note.startswith("the server refused"):
                return 1
            who, by_uid = "owner", None     # the owner is the one who asked
        else:
            print("\n".join(rr.blocked_lines(s)))
            return 1
    if who is None and _registry_goal_owner(args, goal):
        who, by_uid = "owner", None
    _, note = send({"op": "use", "name": name, "by_uid": by_uid, "why": why or None,
                    "goal": goal["uid"] if goal else None}, who)
    comp = cap.this_computer(conn, *(st.conn for _, st in stores))
    print("\n".join(rr.start_answer(conn, name, here=here_comp, caller_comp=comp, goal=goal)))
    if note:
        print(note, file=sys.stderr)
    return 0


def _registry_cmd(args, store, stores) -> int:
    from . import capability as cap
    from . import registry_sync as rs
    words = list(args.words)
    server_own = rs.is_server_copy(store.conn)
    action = _registry_action(words, store.conn if server_own
                              else cap.registry_store(stores).conn)
    if action:
        words.pop(0)
    if server_own:
        # the server's own store, on the server's computer: read the registry
        # it serves, never this computer's shared tier, and say so
        if _registry_writes(action, words):
            print("registry: this store is the server's own registry: make changes from "
                  "one of the owner's computers, so the server checks and records them",
                  file=sys.stderr)
            return 2
        reg, server_copy = store, True
    else:
        reg, server_copy = cap.registry_store(stores), False
    conn = reg.conn
    by = _registry_by(args, store)
    cfg = rs.server_of(store.conn)          # a store that syncs keeps it on the server
    # on the server's copy every computer is another one: their states are
    # what each reported, never this computer's own sessions
    here_comp = cap.HOSTED if server_copy else \
        cap.this_computer(conn, *(st.conn for _, st in stores))
    if server_copy:
        if not args.json:
            print("the server's own registry, read from its store")
    else:
        stale = _registry_ready(conn, cfg, action, here_comp, stores)
        if stale and not args.json:
            print(stale)
    if args.ended and action != "here":
        print("registry: --ended goes with `registry here`", file=sys.stderr)
        return 2
    if _registry_writes(action, words):
        try:                                # before any question on the terminal
            rs.check_writable(conn, cfg)
        except cap.RegistryError as e:
            print(f"registry: {e}", file=sys.stderr)
            return 2
    for line in rs.refused_lines(rs.refused(conn)):
        print(line, file=sys.stderr)

    def send(c, who=None):
        return rs.change(conn, cfg, c, by=who or by, here=here_comp)
    note = None
    try:
        if action in ("map", "here"):
            comp = cap.this_computer(conn, *(st.conn for _, st in stores))
            if action == "map":
                print(json.dumps({"members": cap.all_providers(conn),
                                  "unlisted": cap.unlisted(conn)}, indent=2, default=str)
                      if args.json else "\n".join(cap.map_lines(conn, here_comp)))
                return 0
            from .tasks import own_session_id, session_id
            from .adapters.claude_code_sessions import named_facts
            sid = session_id()
            facts = named_facts(sid, os.getcwd(), comp)
            if args.ended:
                if not own_session_id():
                    print("registry here --ended: set FORNIXDB_SESSION_ID to the session "
                          "that closes", file=sys.stderr)
                    return 2
                print("noted: this session has ended" if cap.end(conn, sid) else
                      f"nothing to end: the registry has no running session {sid}")
                return 0
            if own_session_id():
                # no hook speaks for this session: asking is its sign of life
                cap.beat(conn, facts, sid, reach=cap.OWN_SESSION)
            res = cap.here(conn, facts, sid)
            res["looked_for"] = facts
            if own_session_id() and os.environ.get("CLAUDE_CODE_SESSION_ID"):
                res["note"] = ("FORNIXDB_SESSION_ID and a Claude Code session id are both set; the "
                               "first is used. If you are that Claude Code session, unset "
                               "FORNIXDB_SESSION_ID")
            me = res.get("member")
            res["goal"] = _registry_my_goal(args, conn, by, me["uid"] if me else None,
                                            here_comp, current=False)
            print(json.dumps(res, indent=2, default=str) if args.json
                  else "\n".join(cap.here_lines(res)))
            return 0 if res.get("member") else 1
        if action is None:
            if not words:
                print("\n".join(cap.map_lines(conn, here_comp)))
                return 0
            else:
                res = cap.find(conn, " ".join(words), embedder=reg._auto_resolve_embedder(),
                               effect=args.effect, data=args.data, kind=args.kind,
                               computer=args.computer, confirmed=args.confirmed,
                               here=here_comp)
                if args.json:
                    print(json.dumps(res, indent=2, default=str))
                else:
                    print("\n".join(cap.answer_lines(res, here=here_comp)))
                    if not res["providers"] and len(words) > 1 \
                            and words[0] in ("start", "stop", "release"):
                        print(f"no member is named '{words[1]}': if you meant one, "
                              f"`registry {words[0]} NAME` (`registry map` shows the names)")
                return 0 if res["providers"] else 1
        if action == "goal":
            return _registry_goal_cmd(args, cap, conn, words, by, send, here_comp, stores,
                                      reg._auto_resolve_embedder())
        if action == "wanted":
            from . import registry_run as rr
            if server_copy:
                print("registry wanted: ask on the computer itself: only its own copy knows "
                      "who said starting there", file=sys.stderr)
                return 2
            res = rr.wanted(conn, here_comp, args.computer)
            me = _registry_me(cap, conn, stores)
            print(rr.as_json(res) if args.json
                  else "\n".join(rr.wanted_lines(res, me["name"] if me else None)))
            return 0
        if action == "list":
            rows = cap.all_providers(conn, retired=args.all)
            print(json.dumps(rows, indent=2, default=str) if args.json
                  else "\n".join(cap.list_lines(rows)))
            return 0
        if action in ("confirm", "admit") and args.all and not words:
            return _registry_admit_all(cap, conn, action, send, fresh=(lambda: rs.refresh(
                conn, cfg, here=here_comp, force=True)) if cfg else None)
        if action == "conflicts":
            print("\n".join(rs.conflicts_full(conn)))
            return 0
        if action == "settle":
            ids = [w.lstrip("#") for w in words]
            if not args.all and (not ids or not all(i.isdigit() for i in ids)):
                print("`registry settle N` (the number `registry conflicts` shows) "
                      "or `registry settle --all`", file=sys.stderr)
                return 2
            if not _owner_terminal("settle"):
                return 2
            if args.all:                    # the ones this copy shows, not any newer
                ids = [r[0] for r in conn.execute("SELECT id FROM reg_conflict")] \
                    if rs._has(conn, "reg_conflict") else []
                if not ids:
                    print("no conflicts")
                    return 0
            res, note = send({"op": "settle", "ids": [int(i) for i in ids]}, "owner")
            print(f"{res['settled']} conflict(s) settled")
            if note:
                print(note, file=sys.stderr)
            return 0
        if not words:
            print(f"which provider? `registry {action} NAME`", file=sys.stderr)
            return 2
        name, more = words[0], words[1:]
        if action in ("start", "stop", "release", "starting", "not-now"):
            return _registry_run_cmd(args, cap, conn, action, name, more, by, send,
                                     here_comp, server_copy, stores)
        if action == "show":
            # several names in one call: an agent need not loop in the shell
            out, missing = [], []
            for n in [name, *more]:
                try:
                    p = cap.get(conn, n)
                except cap.RegistryError as e:
                    missing.append(f"registry: {e}")
                    continue
                if not args.json:
                    from . import registry_run as rr
                    p["run_lines"] = rr.show_lines(rr.View(conn, here_comp), p)
                out.append((p, cap.records(conn, n)))
            if args.json:
                docs = [{**p, "records": r} for p, r in out]
                if docs:
                    print(json.dumps(docs[0] if len(docs) == 1 and not more else docs,
                                     indent=2, default=str))
            elif out:
                print("\n\n".join("\n".join(cap.show_lines(p, r, here=here_comp))
                                  for p, r in out))
            for m in missing:
                print(m, file=sys.stderr)
            return 2 if missing and not out else (1 if missing else 0)
        if action == "add":
            f = _registry_fields(args)
            if more and "purpose" not in f:
                f["purpose"] = " ".join(more)
            placed = cap.on_computer(f, here_comp)
            c = {"op": "add", "name": name, "fields": f, "observed": args.observed}
            if args.method:
                c["address"] = {"method": args.method, "computer": args.computer,
                                "endpoint": args.endpoint}
            p, note = send(c)
            said = f"listed {p['name']} (proposed: the owner confirms its limits)"
            said += placed + cap.one_place_note(p) + _cut_note(cap, f, p)
        elif action == "set":
            stray = [f for f, v in (("--what-for", args.what_for), ("--not-for", args.not_for),
                                    ("--note", args.note), ("--outcome", args.outcome))
                     if v is not None]
            if stray:
                verb = lambda f: ("registry capability" if f in ("--what-for", "--not-for")
                                  else "registry record")
                print("registry set: " + "; ".join(f"{f} goes with `{verb(f)}`" for f in stray)
                      + "; nothing was changed", file=sys.stderr)
                return 2
            p, note = send({"op": "set", "name": name, "observed": args.observed,
                            "fields": _registry_fields(args)})
            said = f"changed {p['name']}"
            if args.place:
                said += cap.one_place_note(p)
            # a waiting change is checked against what waits, not what is in force
            said += _cut_note(cap, _registry_fields(args),
                              {**p, **(p.get("pending_proposed") or {})})
            if p.get("pending_proposed"):
                said += ("; its limits are confirmed, so the change to them waits "
                         "for the owner (`registry confirm " + p["name"] + "`)")
        elif action == "address":
            if not args.method:
                print("an address needs --method (message, mcp, http, command, folder, "
                      "in-person)", file=sys.stderr)
                return 2
            p, note = send({"op": "address", "name": name, "method": args.method,
                            "computer": args.computer, "endpoint": args.endpoint})
            said = f"address set for {p['name']}"
        elif action == "seen":
            p, note = send({"op": "seen", "name": name, "method": args.method})
            said = f"{p['name']} marked as seen just now"
        elif action == "record":
            if not args.outcome or not more:
                print('`registry record NAME --outcome done "what was asked, in one line"`',
                      file=sys.stderr)
                return 2
            me = _registry_me(cap, conn, stores)
            goal = _registry_my_goal(args, conn, by, me["uid"] if me else None, here_comp)
            who = _registry_goal_owner(args, goal)
            p, note = send({"op": "record", "name": name, "outcome": args.outcome,
                            "goal": goal["uid"] if goal else None,
                            "by_uid": me["uid"] if me and not who else None,
                            "request": " ".join(more), "rule_cited": args.rule_cited,
                            "note": args.note, "memory_id": args.memory}, who)
            said = f"recorded for {p['name']}: {args.outcome}"
            if goal:
                from .registry_goal import filed_line
                said += "; " + filed_line(goal)
        elif action in ("confirm", "admit"):
            cap.get(conn, name)
            if not _owner_terminal(action):
                return 2
            return _registry_admit(cap, conn, name, send, fresh=(lambda: rs.refresh(
                conn, cfg, here=here_comp, force=True)) if cfg else None)
        elif action == "decline":
            cap.get(conn, name)
            if not _owner_terminal(action):
                return 2
            return _registry_decline(cap, conn, name, send, fresh=(lambda: rs.refresh(
                conn, cfg, here=here_comp, force=True)) if cfg else None)
        elif action == "remove-rule":
            cap.get(conn, name)
            if not _owner_terminal(action):
                return 2
            return _registry_remove_rule(cap, conn, name, send, fresh=(lambda: rs.refresh(
                conn, cfg, here=here_comp, force=True)) if cfg else None)
        elif action == "retire":
            p, note = send({"op": "retire", "name": name})
            said = f"retired {p['name']}: no longer found by lookups"
        elif action == "rename":
            if not more:
                print("`registry rename OLD NEW`", file=sys.stderr)
                return 2
            p, note = send({"op": "rename", "name": name, "new": more[0]})
            if p.get("rename_proposed"):
                said = (f"rename of {p['name']} to {p['rename_proposed']} proposed; it waits "
                        f"for the owner (`registry admit {p['name']}`)")
            else:
                said = f"renamed to {p['name']}; '{name}' still finds it"
        else:  # capability
            c, note = send({"op": "capability", "name": name,
                            "what_for": args.what_for or (" ".join(more) or None),
                            "not_for": args.not_for})
            print(f"capability {c['name']}: {c['what_for'] or 'no description'}"
                  + (f" (not for: {c['not_for']})" if c["not_for"] else ""))
            if note:
                print(note, file=sys.stderr)
            return 0
    except cap.RegistryError as e:
        print(f"registry: {e}", file=sys.stderr)
        return 2
    if note and note.startswith("the server refused"):
        print(f"registry {action}: not kept: {note}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(p, indent=2, default=str))
    else:
        print(said)
    if note:
        print(note, file=sys.stderr)
    return 0


def _timer_text(tm, path, conn) -> str:
    if tm.disabled_by_env():
        return "background timer: off here (FORNIXDB_TIMER=off)"
    if tm.turned_off(conn):
        return "background timer: off (`fornixdb sync timer on` to bring it back)"
    have = tm.installed(path)
    if have is None:
        return "background timer: not set up yet (the next sync sets it up)"
    if have != tm.command(path):
        return "background timer: points at an old install (the next sync fixes it)"
    return f"background timer: on, every {tm.INTERVAL_MIN} minutes ({tm.where()})"


def _sync_cmd(args, store) -> int:
    import time
    from . import sync as sy
    from .push import PushError, read_token
    if args.config:            # a system timer has no shell environment
        os.environ["FORNIXDB_SYNC_CONFIG"] = args.config
    path = Path(args.db or default_db_path()).expanduser()
    conn = store.conn
    boxed = bool(args.inbox or args.inbox_from or args.no_inbox)
    if boxed and args.action != "set":
        print("--inbox, --inbox-from and --no-inbox go with `sync set`", file=sys.stderr)
        return 2
    auto = bool(args.inbox) and not any(t.strip() for t in args.inbox)
    from . import timer as tm
    if args.timer_state and args.action != "timer":
        print(f"sync: '{args.timer_state}' goes with `sync timer`", file=sys.stderr)
        return 2
    if args.action == "timer":
        if not sy.load(path):
            print(f"{path} does not sync, so it has no timer: "
                  "`fornixdb sync set --to URL` first", file=sys.stderr)
            return 2
        if args.timer_state == "off":
            tm.set_off(conn, True)
            gone = tm.remove(path)
            print(("background sync timer removed" if gone else "no background sync timer "
                   "was set up") + "; it stays off (`fornixdb sync timer on` brings it back)")
            return 0
        if args.timer_state == "on":
            tm.set_off(conn, False)
            if tm.disabled_by_env():
                print("FORNIXDB_TIMER=off is set, so no timer is set up", file=sys.stderr)
                return 1
            msg = tm.ensure(path, conn)
            print(msg or f"background sync timer already on ({tm.where()})")
            return 1 if msg and msg.startswith("could not") else 0
        print(_timer_text(tm, path, conn))
        return 0
    if args.action == "set":
        have = sy.load(path)
        want = "both" if args.two_way else "push" if args.push_only else None
        box = None                                     # None: keep what is set
        if args.no_inbox:
            if args.inbox or args.inbox_from:
                print("sync set: --no-inbox can't go with --inbox", file=sys.stderr)
                return 2
            box = {}
        elif boxed:
            if (want or (sy.mode(have) if have else "push")) != "push":
                print("sync set: an inbox needs push-only sync; two-way already "
                      "fetches everything (add --push-only to switch)", file=sys.stderr)
                return 2
            old = {} if auto else sy.inbox(have) or {}
            try:
                box = sy.clean_inbox({"topics": args.inbox or old.get("topics"),
                                      "from": args.inbox_from or old.get("from")},
                                     strict=True)
                if auto and not box:
                    box = "auto"
            except ValueError as e:
                print(f"sync set: {e}", file=sys.stderr)
                return 2
            if not box:
                print("sync set: --inbox-from needs --inbox TOPIC", file=sys.stderr)
                return 2
        if not args.to:
            if have and boxed:
                m = want or sy.mode(have)
                sy.set_mode(path, conn, m)
                sy.save(path, have["url"], have["token"], ca_file=have.get("ca_file"),
                        insecure_lan=bool(have.get("insecure_lan")), mode=m, inbox=box)
                print(f"{path}: {_SYNC_MODE_TEXT[m]}")
                now = sy.load(path)
                if m == "push":
                    print(f"  {_inbox_text(sy.inbox(now), sy.auto_inbox(now))}")
                return 0
            if not (have and want):
                print("sync set: --to URL is required" + (
                    " (or --push-only / --two-way to change the mode)" if have else ""),
                    file=sys.stderr)
                return 2
            sy.set_mode(path, conn, want)
            print(f"{path}: {_SYNC_MODE_TEXT[want]}")
            return 0
        try:
            token = read_token(args.token_file)
            # naming no mode keeps the one a syncing store already has
            m = want or (sy.mode(have) if have else "push")
            if have:
                sy.set_mode(path, conn, m)
            sy.save(path, args.to, token, ca_file=args.ca_file,
                    insecure_lan=args.insecure_lan, mode=m, inbox=box)
            if m == "both" and not have:
                sy.fetch_all_again(conn)    # it may have synced before, push-only
        except (PushError, OSError) as e:
            print(f"sync set: {e}", file=sys.stderr)
            return 1
        n = sy.enable_journal(conn)
        print(f"{path} now syncs with {sy.base_url(args.to)}")
        print(f"  {_SYNC_MODE_TEXT[m]}")
        now = sy.load(path)
        if m == "push":
            print(f"  {_inbox_text(sy.inbox(now), sy.auto_inbox(now))}")
        if n:
            print(f"  {n} existing memories are queued: the first sync sends them all")
        msg = tm.ensure(path, conn)
        if msg:
            print(f"  {msg}")
        print("  run `fornixdb sync` now, or let the next session end do it")
        return 0
    if args.action == "off":
        tm.remove(path)
        had = sy.forget(path)
        sy.disable_journal(conn)
        print(f"{path} no longer syncs" if had else f"{path} was not syncing")
        return 0
    if args.action == "status":
        st = sy.status(conn, path)
        if not st["configured"]:
            print(f"{path}: not syncing (local only)")
            return 0
        print(f"{path} syncs with {st['url']}")
        print(f"  {_SYNC_MODE_TEXT[st['mode']]}")
        if st["mode"] == "push":
            print(f"  {_inbox_text(st['inbox'], st['auto_inbox'])}")
        if st["old_origins"]:
            print(f"  {_OLD_ORIGINS}")
        print(f"  last sync:  {st['last'] or 'never'}")
        print(f"  waiting to send: {st['pending']} memor{'y' if st['pending'] == 1 else 'ies'}")
        print(f"  {_timer_text(tm, path, conn)}")
        if st["last_error"]:
            print(f"  last error: {st['last_error']}")
        if st["clocks"]:
            print(f"  {st['clocks']}")
        return 0
    cfg = sy.load(path)
    if not cfg:
        if not args.quiet:
            print(f"{path} does not sync: `fornixdb sync set --to URL` first",
                  file=sys.stderr)
        return 2
    lock = sy.acquire_lock(path)
    if lock is None:
        if not args.quiet:
            print("a sync of this store is already running", file=sys.stderr)
        return 0
    try:
        rep = sy.run(conn, cfg, work_dir=path.parent)
    except (sy.SyncError, OSError) as e:
        sy._set_meta(conn, sync_last_error=f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {e}")
        if not args.quiet:
            print(f"sync: {e} (this store keeps working; the next sync catches up)",
                  file=sys.stderr)
        return 1
    finally:
        lock.unlink(missing_ok=True)
    # a store that syncs keeps its background timer in place: this is how a
    # computer that upgraded gets one, and how a moved venv gets fixed
    timer_msg = tm.ensure(path, conn)
    if not args.quiet:
        if timer_msg:
            print(timer_msg, file=sys.stderr)
        back = (f"fetched {rep['fetched']} ({rep['inserted']} new here)"
                if rep["mode"] == "both" else f"{rep['corrected']} corrected here")
        if rep["delivered"]:
            back += f", {rep['delivered']} new in this computer's inbox"
        print(f"synced with {rep['server']}: sent {rep['sent']}, {back}")
        for a in rep.get("arrived", [])[:20]:
            print(f"  arrived: server #{a['server']} -> #{a['local']} here  "
                  f"{one_line(a['gist'], 70)}")
        if len(rep.get("arrived", [])) > 20:
            print(f"  … and {len(rep['arrived']) - 20} more")
        if rep.get("server_restored"):
            print("  the server's store was put back from a backup: everything here was "
                  "sent again, so it has what the backup missed. A link removed after that "
                  "backup can be back: `unlink` it again")
        if rep.get("clocks"):
            print(f"  {rep['clocks']}", file=sys.stderr)
        if n := rep.get("held_unlinks"):
            print(f"  note: this server is older than `unlink`, so {n} removed link"
                  f"{' waits' if n == 1 else 's wait'} here until it is upgraded",
                  file=sys.stderr)
        if rep["old_server"]:
            print("  note: this server is older than push-only sync, so corrections "
                  "made there can't come back until it is upgraded", file=sys.stderr)
        elif rep["old_inbox"]:
            print("  note: this server is older than inboxes, so nothing can be "
                  "fetched for this one until it is upgraded", file=sys.stderr)
        elif rep["old_origins"]:
            print(f"  note: {_OLD_ORIGINS}", file=sys.stderr)
    return 0


def _push_cmd(args, store, stores) -> int:
    from .push import PushError, mark_pushed, push, read_token
    if args.shared:
        if len(stores) < 2:
            print("push: no shared tier is open (--no-shared?)", file=sys.stderr)
            return 2
        local, lpath = stores[-1][1], Path(shared_db_path())
    else:
        local, lpath = store, Path(args.db or default_db_path()).expanduser()
    url = args.to or os.environ.get("FORNIXDB_URL", "")
    if not url:
        print("push: no server: pass --to URL or set FORNIXDB_URL", file=sys.stderr)
        return 2
    if args.freeze and args.dry_run:
        print("push: --freeze needs a real push, not --dry-run", file=sys.stderr)
        return 2

    def progress(sent, size):
        if sys.stderr.isatty():
            print(f"\r  uploading {sent / size:6.1%}  ({sent // 1024} of "
                  f"{size // 1024} KiB)", end="" if sent < size else "\n",
                  file=sys.stderr, flush=True)

    try:
        out = push(local.conn, url, read_token(args.token_file), label=args.label,
                   dry_run=args.dry_run, ca_file=args.ca_file,
                   insecure_lan=args.insecure_lan, work_dir=lpath.parent,
                   progress=progress)
    except (PushError, OSError) as e:
        print(f"push: {e}", file=sys.stderr)
        return 1
    print(f"push {lpath} -> {url}")
    print("\n".join(out.get("report", [])))
    if not args.dry_run:
        mark_pushed(local.conn, url, freeze=args.freeze)
        if args.freeze:
            print(f"local store frozen (read-only): {lpath}\n"
                  "  undo with `fornixdb config frozen off`")
        else:
            print("local store left writable. Once this machine's sessions use the "
                  "server, run push again with --freeze (it skips what already "
                  "arrived).")
    return 0


def _moved_to(db_path) -> str | None:
    """Where an existing store was pushed (`fornixdb push`), or None."""
    import sqlite3
    path = Path(db_path).expanduser()
    if not path.exists():
        return None
    try:
        from .db import refuse_emptied
        refuse_emptied(path)
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            r = c.execute("SELECT value FROM meta WHERE key = 'pushed_to'").fetchone()
        finally:
            c.close()
    except sqlite3.Error:
        return None
    return r[0] if r else None


def _remote_argv(argv: list) -> list:
    """The command line minus the options that pick a LOCAL store."""
    out, i = [], 0
    while i < len(argv):
        a = argv[i]
        if a in ("--db",):
            i += 2
            continue
        if a.startswith("--db=") or a in ("--no-shared", "--create"):
            i += 1
            continue
        out.append(a)
        if not a.startswith("-"):
            out.extend(argv[i + 1:])        # the verb and everything after it
            break
        i += 1
    return out


def _run_remote(args, argv: list) -> int | None:
    """Run a memory verb on the server when this machine is in remote mode.
    None = stay local: no remote config, a shared-tier write (the shared tier
    is this machine's own), or an explicit --db naming a store that was never
    pushed (some other store on this machine)."""
    from . import remote as rm
    try:
        rc = rm.remote_config()
    except (rm.RemoteError, OSError, ValueError) as e:
        print(f"[warn] remote mode is misconfigured ({e}); using the local store",
              file=sys.stderr)
        return None
    if rc is None or getattr(args, "shared", False):
        return None
    explicit = args.db or os.environ.get(DEFAULT_DB_ENV)
    if explicit:
        moved = _moved_to(explicit)
        if not moved:
            return None
        print(f"[remote] this store moved to {moved}; answering from the server",
              file=sys.stderr)
    try:
        from .tasks import session_id
        from .answer_guard import drop_large
        out = rc.hook("/cli", {"argv": drop_large(_remote_argv(argv)), "cwd": os.getcwd(),
                               "session_id": session_id()}, timeout=60)
    except rm.RemoteError as e:
        print(f"fornixdb: {rc.url} not reachable ({e}). Nothing was "
              f"{'stored' if args.cmd in REMOTE_WRITE_VERBS else 'read'}.",
              file=sys.stderr)
        return 1
    sys.stdout.write(out.get("stdout", ""))
    sys.stderr.write(out.get("stderr", ""))
    return int(out.get("rc") or 0)


def _remote_cmd(args) -> int:
    from . import remote as rm
    from .push import PushError, read_token
    rc = args.remote_cmd
    try:
        if rc == "set":
            tok = read_token(args.token_file)
            cli = rm.RemoteClient(args.to, tok, ca_file=args.ca_file,
                                  insecure_lan=args.insecure_lan)
            who = cli.hook("/hook/ping", {}, timeout=10)     # prove it before saving
            path = rm.save_config(args.to, tok, ca_file=args.ca_file,
                                  insecure_lan=args.insecure_lan)
            print(f"saved {path}\n  server: {cli.url}\n  this machine writes as: "
                  f"{who.get('client')}  (scope: {' '.join(who.get('scope', []))})")
            print("Claude Code hooks use the server from their next run; the hook "
                  "commands in settings.json do not change.")
        elif rc == "show":
            d = rm.load_config()
            if not d:
                print("local mode: hooks use the --db store in their command")
            else:
                print(f"remote mode ({d['source']}): {rm.base_url(d['url'])}")
                try:
                    who = rm.remote_config().hook("/hook/ping", {}, timeout=10)
                    print(f"  server answers; this machine writes as {who.get('client')}")
                except rm.RemoteError as e:
                    print(f"  NOT reachable now: {e}")
            n = rm.outbox_count()
            if n:
                print(f"outbox: {n} session capture(s) waiting to be sent")
        elif rc == "off":
            print("remote config removed: hooks use their local --db store again"
                  if rm.clear_config() else "already in local mode")
            if os.environ.get("FORNIXDB_URL"):
                print("note: FORNIXDB_URL is still set in this environment")
        elif rc == "flush":
            cli = rm.remote_config()
            if cli is None:
                print("local mode: nothing to flush to", file=sys.stderr)
                return 1
            sent, left = cli.flush()
            print(f"sent {sent}; {left} still waiting")
    except (rm.RemoteError, PushError, OSError, ValueError) as e:
        print(f"remote: {e}", file=sys.stderr)
        return 1
    return 0


def _event_arg(text: str | None, flag: str) -> str | None:
    """An event time as typed (ISO, or a phrase such as "yesterday 3pm") as ISO."""
    if not text:
        return None
    from .timeparse import parse_event
    try:
        return parse_event(text).isoformat()
    except ValueError as e:
        raise ValueError(f"{flag}: {e}") from None


def _dispatch(p, args, store, stores) -> int:
    if args.cmd == "init":
        print(f"store ready: {args.db or default_db_path()}")
        if not args.no_shared:
            print(f"shared tier:  {shared_db_path()}")

    elif args.cmd == "store":
        target = stores[-1][1] if (args.shared and len(stores) > 1) else store
        from .context import project_of_name
        held, chain_project = project_of_name(target, args.name)
        if args.project is None and held:
            args.project = chain_project       # a new edition keeps its chain's
        elif args.project is None and not args.shared:
            from .context import project_for_write
            args.project, why = project_for_write(target, args.gist,
                                                  cwd=REMOTE_CWD.get())
            if args.project:
                src = ("named at the start of the gist" if why == "gist"
                       else "from the working directory")
                print(f"  project: {args.project} ({src}; --project <name> "
                      f"overrides, --project '' files it under none)",
                      file=sys.stderr)
        elif args.project == "":
            args.project = None
        try:
            when, when_end = (_event_arg(args.event_time, "--event-time"),
                              _event_arg(args.event_time_end, "--event-time-end"))
        except ValueError as e:
            print(f"not stored: {e}", file=sys.stderr)
            return 2
        try:
            replaced = _replaced_ids(target, args)
        except ValueError as e:
            print(f"not stored: {e}", file=sys.stderr)
            return 1
        try:
            mem_id = target.store(
                args.gist, args.detail, kind=args.kind, name=args.name,
                topics=args.topic, project=args.project,
                event_time=when, event_time_end=when_end,
                session_id=args.session_id, salience=args.salience,
                source=args.source, source_ref=args.source_ref,
                # every agent reads the shared tier with full trust, so shared
                # rows carry who wrote them (B3); own-store rows are implicit
                writer=(REMOTE_WRITER.get()
                        or (_agent_label(store) if args.shared else None)),
            )
        except FrozenStoreError as e:
            print(f"not stored: {e}", file=sys.stderr)
            return 1
        where = "shared:" if (args.shared and len(stores) > 1) else ""
        print(f"stored #{where}{mem_id}")
        if args.name:
            prev = target.conn.execute(
                "SELECT related_id FROM memory_link WHERE memory_id = ? "
                "AND relation = 'supersedes'", (mem_id,)).fetchone()
            if prev:
                print(f"  supersedes #{where}{prev['related_id']} (same name "
                      f"'{args.name}'; `lineage {args.name}` reads the history)")
        for old_id in replaced:
            try:
                target.supersede(old_id, mem_id)
            except (FrozenStoreError, ValueError) as e:
                print(f"  stored, but #{where}{old_id} was not replaced: {e}", file=sys.stderr)
                return 1
            print(f"  supersedes #{where}{old_id} (kept, tombstoned)")
        # Say it out loud rather than splitting silently: the writer is usually
        # an agent, and the point is that the NEXT gist arrives the right size.
        if len(args.gist) > GIST_MAX_CHARS:
            print(f"  note: gist was {len(args.gist)} chars — split at "
                  f"{GIST_MAX_CHARS}, overflow moved into detail (`show "
                  f"{mem_id}` still has it). A gist is what recall returns and "
                  f"what a proactive push cuts to 200 chars, so put the headline "
                  f"in --gist and the body in --detail.", file=sys.stderr)
        # Topics are half of what lets the field cluster memories at all: a
        # project whose memories carry none has no edges to settle on. Coverage
        # fell from 89% to 32% over one month of untagged writes, so say it at
        # the moment the memory is written rather than in a report nobody reads.
        if not args.topic:
            print(f"  note: no --topic. Topics are how memories find each other "
                  f"— a project whose memories have none cannot cluster, and "
                  f"recall falls back to words alone. Add one or more with "
                  f"`--topic <name>` when storing, or `tag {mem_id} <name>` now.",
                  file=sys.stderr)
        linked = target.conn.execute(
            "SELECT related_id FROM memory_link WHERE memory_id = ? "
            "AND relation = 'relates'", (mem_id,)).fetchall()
        if linked:
            print("  linked " + ", ".join(f"#{r['related_id']}" for r in linked)
                  + " (from [[wikilinks]])")
        from .tasks import finished_hint
        hint = finished_hint(store, args.gist, args.project,
                             here=REMOTE_WRITER.get() is not None)
        if hint:
            print(f"  note: {hint}", file=sys.stderr)
        if held:
            from .consolidate import stale_status_note
            stale = stale_status_note(args.name, args.gist + "\n" + (args.detail or ""))
            if stale:
                print(f"  note: {stale}", file=sys.stderr)
        from .consolidate import said_note, supersede_suggestion
        said, said_ids = said_note(target, mem_id)
        for ln in said.splitlines():
            print(f"  note: {ln}", file=sys.stderr)
        sug = supersede_suggestion(target, mem_id, args.gist + " " + (args.detail or ""),
                                   args.kind)
        if sug and sug["id"] in said_ids:
            pass        # said above, in the writer's own words
        elif sug and sug.get("reason") == "resolves":
            print(f"  note: this MIGHT close open task memory #{sug['id']} "
                  f"\"{one_line(sug['gist'], 60)}\" — a guess from wording; read that "
                  f"memory first, then `supersede {sug['id']} {mem_id}` only if "
                  f"it really is closed", file=sys.stderr)
        elif sug:
            print(f"  note: closely matches #{sug['id']} \"{one_line(sug['gist'], 60)}\" "
                  f"(cos {sug['cosine']}) — if this updates it, "
                  f"`supersede {sug['id']} {mem_id}`; if related, "
                  f"`link {mem_id} {sug['id']}`", file=sys.stderr)

    elif args.cmd == "errors" and args.large_answers:
        from . import answer_guard as ag, errlog
        log = errlog.path_for_store(store)
        log = log.with_name(ag.LOG_NAME) if log else None
        got = ag.recent(log, args.hours)
        if args.json:
            print(json.dumps(got, indent=2))
        elif not got:
            print(f"no answers over {ag.LIMIT:,} characters in the last {args.hours:g}h")
        else:
            for e in got:
                print(ag.line(e))
            print(f"({len(got)} in the last {args.hours:g}h — {log})")

    elif args.cmd == "errors":
        from . import errlog
        log = errlog.path_for_store(store)
        errs = errlog.recent(log, args.hours)
        if args.json:
            print(json.dumps(errs, indent=2))
        elif not errs:
            print(f"no FornixDB failures in the last {args.hours:g}h"
                  + (f" ({log})" if log else " (in-memory store: no journal)"))
        else:
            for e in errs:
                print(f"{e.get('ts')}  {e.get('where')}  {e.get('error')}: "
                      f"{e.get('message')}")
            print(f"({len(errs)} in the last {args.hours:g}h — {log})")

    elif args.cmd == "remind":
        from .prospective import remind
        try:
            r = remind(store, args.what, args.when, urgent=args.urgent,
                       project=args.project, topics=args.topic, source="cli")
        except (ValueError, FrozenStoreError) as e:
            print(f"not stored: {e}", file=sys.stderr)
            return 1
        tag = " URGENT (nags until `fornixdb ack`)" if args.urgent else ""
        print(f"reminder #{r['id']} due {r['due']}{tag}: {one_line(r['gist'])}")

    elif args.cmd == "due":
        from .prospective import audit, due as due_now, upcoming
        from .tasks import session_id as host_session
        if args.audit:
            arows = audit(store)
            if not arows:
                print("no reminders ever stored.")
            for r in arows:
                urg = " URGENT" if r["urgent"] else ""
                print(f"#{r['id']} due {r['due']}{urg}  [{r['status']}]  {one_line(r['gist'])}")
            return 0
        rows = due_now(store, deliver=not args.peek, session=host_session())
        if not rows:
            print("nothing due.")
        for r in rows:
            mark = "(peek)" if args.peek else "(delivered)"
            if r["urgent"]:
                mark = ("(peek)" if args.peek else
                        f"(URGENT — delivery {r['deliveries']}, repeats until ack)")
            print(f"#{r['id']} due {r['due']} {mark}  {one_line(r['gist'])}")
        if args.upcoming is not None:
            ahead = upcoming(store, within_hours=args.upcoming)
            if ahead:
                print(f"upcoming (next {args.upcoming:g}h):")
                for r in ahead:
                    print(f"  #{r['id']} due {r['due']}  {one_line(r['gist'])}")

    elif args.cmd == "ack":
        from .prospective import ack
        n = ack(store)
        print(f"acknowledged {n} urgent reminder{'s' if n != 1 else ''}."
              if n else "nothing was nagging.")

    elif args.cmd == "recall":
        since = until = None
        if args.when:
            try:
                s, e = parse_when(args.when)
            except ValueError as err:
                p.error(str(err))
            since, until = s.isoformat(), e.isoformat()
        if args.since:
            since = _time_bound(p, args.since, "since")
        if args.until:
            until = _time_bound(p, args.until, "until")
        rows = multi_recall(stores, args.query, limit=args.limit, kind=args.kind,
                            project=args.project, since=since, until=until,
                            related=args.related, include_superseded=args.all,
                            topics=args.topic, exclude_topics=args.exclude_topic,
                            order=args.order)
        from .proactive import log_pull_decisions
        log_pull_decisions(store, args.query, rows)
        if not args.json:
            _registry_pointer(stores, args.query)
        _print_rows(rows, args.json, args.max_chars)
        if not rows:
            _project_hint(stores, args.project)
            from .sync import hosted_hint
            hint = hosted_hint(store.conn)
            if hint:
                print(hint, file=sys.stderr)

    elif args.cmd == "task":
        return _task_cmd(args, store)

    elif args.cmd == "registry":
        return _registry_cmd(args, store, stores)

    elif args.cmd == "brief":
        active = None
        if not args.project:
            from .context import known_project_for_cwd
            active = known_project_for_cwd(store)
        b = multi_brief(stores, project=args.project, days=args.days,
                        active_project=active)
        if not b.get("recent"):
            _project_hint(stores, args.project)
        from . import tasks
        remote = REMOTE_WRITER.get() is not None
        # the folder is this computer's, so it says nothing about a remote
        # caller's project, nor about another one named with --project
        from .context import goals_file
        goals = None if remote or args.project else goals_file()
        if args.json:
            b["goals_file"] = goals
            b["tasks"] = tasks.view(store, here=remote, timeout=4)["tasks"]
            b["consolidation"] = consolidate_status(store)
            from . import errlog
            b["failures"] = errlog.recent(errlog.path_for_store(store), 24)
            print(json.dumps(b, indent=2, default=str))
        else:
            if b.get("threads"):
                print("--- where threads stand (current status per project; "
                      "`lineage <id>` walks the arc) ---")
                for m in b["threads"]:
                    sid = f"{m['_store']}:{m['id']}" if m.get("_store") else m["id"]
                    eds = f"{m.get('editions') or 1}{'+' if m.get('editions_capped') else ''}"
                    print(f"#{sid:<7} {(m['event_time'] or '')[:10]}  "
                          f"{str(m.get('project') or '-')[:14]:<15} "
                          f"{one_line(m.get('gist'), 76)}  [{eds} ed.]")
            open_tasks = tasks.brief_lines(store, args.project or active, here=remote)
            if open_tasks:
                print("--- open shared tasks (`task done NAME STEP` as soon as a step is "
                      "done; `task list` before saying something is open) ---")
                print("\n".join(open_tasks))
            if goals:
                print(f"--- this project's goals: {goals} (when the list of work runs "
                      "out, write the next one from them) ---")
            print(f"--- recent sessions (since {b['since']}) ---")
            _print_rows(b["recent"], False)
            folded = b.get("recent_folded") or {}
            if folded:
                print("  (also: " + ", ".join(
                    f"{n} more from {label}" for label, n in
                    sorted(folded.items(), key=lambda kv: -kv[1]))
                    + " — `timeline --project <name>` lists them)")
            print("--- most salient standing knowledge ---")
            _print_rows(b["salient"], False)
            st = consolidate_status(store)
            if st["due"] and st["new_memories"] >= DUE_MIN_NEW:
                print(f"--- consolidation DUE: {st['reason']} "
                      f"(run a pass, then `consolidate done`) ---")
            # markdown staleness: the dream's standing flags, revalidated
            # cheaply (mtime + distinct-pair) — one line, only when something
            # is actually still stale
            # failures a caller swallowed (a hook, a background program) —
            # one line, only when something actually failed
            from . import errlog
            err_line = errlog.summary_line(errlog.path_for_store(store))
            if err_line:
                print(err_line)
            from . import answer_guard as ag
            _el = errlog.path_for_store(store)
            big_line = ag.summary_line(_el.with_name(ag.LOG_NAME) if _el else None)
            if big_line:
                print(big_line)
            reg_line = _registry_brief_line(store)
            if reg_line:
                print(reg_line)
            from .markdown_stale import brief_line
            stale_line = brief_line(store)
            if stale_line:
                print(stale_line)
            # a reminder that fired into a session but was never followed up
            # (no closing supersede) resurfaces here instead of evaporating —
            # the #611 loss mode: delivered mid-unrelated-session, lost 3 days
            from .prospective import delivered_unresolved
            for r in delivered_unresolved(store):
                print(f"--- reminder delivered {r['delivered_at']} but never "
                      f"followed up: #{r['id']} {one_line(r['gist'], 90)} "
                      f"(close with a supersede, or forget it) ---")
            from .sync import hosted_hint
            hint = hosted_hint(store.conn)
            if hint:
                print(hint)

    elif args.cmd == "consolidate":
        if args.action == "done":
            ts = mark_done(store)
            print(f"consolidation pass recorded at {ts}")
        elif args.action == "propose":
            from .consolidate import propose
            work = propose(store)
            if args.json:
                print(json.dumps(work, indent=2, default=str))
            else:
                print(f"--- distill sessions ({len(work['distill'])}) ---")
                _print_some(work["distill"], lambda d: f"eff {d['eff_salience']:.2f} "
                                                       f" {one_line(d['gist'], 90)}")
                print(f"--- rewrite poor gists ({len(work['gists'])}) ---")
                _print_some(work["gists"],
                            lambda g: f"{g['problem']}: {one_line(g['gist'], 90)}")
                tl = work.get("topicless") or []
                if tl:
                    n_sug = sum(1 for t in tl if t["suggest"])
                    print(f"--- tag untagged memories ({len(tl)}, {n_sug} with a "
                          f"suggestion) — topics are half the glue the field "
                          f"clusters on ---")
                    for t in tl[:20]:
                        sug = (" ".join(f"--topic {x}" for x in t["suggest"])
                               or "(no suggestion — needs a human eye)")
                        print(f"#{t['id']:<5} {sug}   {one_line(t['gist'], 60)}")
                    if len(tl) > 20:
                        print(f"      … and {len(tl) - 20} more")
                print(f"--- older notes a newer one settles ({len(work.get('resolutions', []))}) ---")
                for m in work.get("resolutions", []):
                    print(f"supersede old=#{m['ids'][0]} new=#{m['ids'][1]} "
                          f"{pair_evidence(m)} ({m['kinds'][0]}/{m['kinds'][1]})")
                    for g in m["gists"]:
                        print(f"        {one_line(g or '', 90)}")
                print(f"--- merge near-duplicates ({len(work['merges'])}) ---")
                for m in work["merges"]:
                    print(f"#{m['ids'][0]} + #{m['ids'][1]} cos {m['cosine']:.2f} ({m['kind']})")
                    for g in m["gists"]:
                        print(f"        {one_line(g, 90)}")
                print(f"--- check for contradictions ({len(work['contradictions'])}) ---")
                for m in work["contradictions"]:
                    print(f"#{m['ids'][0]} ~ #{m['ids'][1]} cos {m['cosine']:.2f} ({m['kind']})")
                    for g in m["gists"]:
                        print(f"        {one_line(g, 90)}")
                print(f"--- reality check: pointers to missing files "
                      f"({len(work.get('reality', []))}) ---")
                for m in work.get("reality", []):
                    print(f"#{m['id']:<5} MISSING {m['path']}")
                    print(f"        {one_line(m['gist'], 90)}")
                print(f"--- markdown staleness: open notes possibly overtaken "
                      f"({len(work.get('markdown_stale', []))}) ---")
                for m in work.get("markdown_stale", []):
                    print(f"{m['file']} (#{m['file_id']}, edited {m['edited'][:10]}) "
                          f"still says: {m['marker'][:70]}")
                    print(f"        overtaken by #{m['overtaken_by']} "
                          f"({m['epi_time']}) cos {m['cosine']:.2f}: "
                          f"{one_line(m['epi_gist'], 70)}")
                print(f"--- chronic push-noise: judge disposition "
                      f"({len(work.get('chronic', []))}) ---")
                for m in work.get("chronic", []):
                    print(f"#{m['id']:<5} pushed or listed {m['pushed']}x, used 0, "
                          f"pulled {m['pulls']}x ({m['kind']})")
                    print(f"        {one_line(m['gist'], 90)}")
                print(f"--- re-project mis-scoped memories "
                      f"({len(work.get('reproject', []))}) ---")
                for m in work.get("reproject", []):
                    print(f"#{m['id']:<5} {m['current'] or '(none)'} -> "
                          f"{m['proposed']}  margin {m['margin']:.3f}")
                    print(f"        {one_line(m['gist'], 90)}")
                _abl = (work.get("pair_totals") or {}).get("associations", 0)
                _more = (f" of {_abl}" if _abl > len(work["associations"]) else "")
                print(f"--- weave new associations "
                      f"({len(work['associations'])}{_more}) ---")
                for m in work["associations"]:
                    print(f"#{m['ids'][0]} <-> #{m['ids'][1]} cos {m['cosine']:.2f} "
                          f"({m['kinds'][0]}/{m['kinds'][1]})")
                    for g in m["gists"]:
                        print(f"        {one_line(g, 90)}")
        else:
            print(json.dumps(consolidate_status(store), indent=2, default=str))

    elif args.cmd == "dream":
        from .consolidate import dream
        try:
            rep = dream(store, weave=args.weave, done=args.done)
            # Repeat the GENERATIVE half only. Weaving is the one move here that
            # is purely additive, so repeating it is safe in a way that
            # repeating a judgement move would not be; the pass still opens once
            # and closes once, and the report rendered below is the final state.
            woven_total = rep.get("woven", 0)
            passes = 1
            if args.weave and not args.done and args.passes > 1:
                while passes < args.passes and rep["work"]["associations"]:
                    rep = dream(store, weave=True)
                    woven_total += rep.get("woven", 0)
                    passes += 1
                print(f"wove {woven_total} connection(s) over {passes} pass(es)"
                      + (f"; {len(rep['work']['associations'])} still proposed"
                         if rep["work"]["associations"] else "; backlog empty"))
        except FrozenStoreError as e:
            print(f"not dreamed: {e}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(rep, indent=2, default=str))
        else:
            print(rep["narrative"])
            work = rep["work"]
            # on done the wake narrative already names the remaining heal
            # candidates; the full worklist is the entering (not-done) view
            if work.get("resolutions") and not args.done:
                print(f"\n--- older notes a newer one settles "
                      f"({len(work['resolutions'])}) — supersede the old one "
                      "(accept a reviewed pair with: link <a> <b> "
                      "--relation distinct) ---")
                for m in work["resolutions"]:
                    print(f"supersede old=#{m['ids'][0]} new=#{m['ids'][1]} "
                          f"{pair_evidence(m)} ({m['kinds'][0]}/{m['kinds'][1]})")
                    print(f"        old: {one_line(m['gists'][0] or '', 80)}")
                    print(f"        new: {one_line(m['gists'][1] or '', 80)}")
            if work["contradictions"] and not args.done:
                print(f"\n--- possible outdated memories to reconcile "
                      f"({len(work['contradictions'])}) — supersede the stale one "
                      "(accept a reviewed pair with: link <a> <b> "
                      "--relation distinct) ---")
                for m in work["contradictions"]:
                    print(f"#{m['ids'][0]} ~ #{m['ids'][1]} cos {m['cosine']:.2f} ({m['kind']})")
                    for g in m["gists"]:
                        print(f"        {one_line(g, 90)}")
            if work.get("reality") and not args.done:
                print(f"\n--- reality check ({len(work['reality'])}) — a live memory "
                      "points at a file that isn't there (fix or supersede it; "
                      "accept a reviewed one with: tag <id> reality-ok) ---")
                for m in work["reality"]:
                    print(f"#{m['id']:<5} MISSING {m['path']}")
                    print(f"        {one_line(m['gist'], 90)}")
            if work.get("markdown_stale") and not args.done:
                print(f"\n--- markdown staleness ({len(work['markdown_stale'])}) "
                      "— a file's open PICKUP/NEXT block looks overtaken by a "
                      "later session (rewrite the file — a fresh save clears "
                      "the flag; accept a reviewed pair with: link <file-row> "
                      "<session-row> --relation distinct) ---")
                for m in work["markdown_stale"]:
                    print(f"{m['file']} (#{m['file_id']}, edited {m['edited'][:10]}) "
                          f"still says: {m['marker'][:70]}")
                    print(f"        overtaken by #{m['overtaken_by']} "
                          f"({m['epi_time']}) cos {m['cosine']:.2f}: "
                          f"{one_line(m['epi_gist'], 70)}")
            if work.get("secrets") and not args.done:
                _print_secrets(work["secrets"],
                               "— looks like a credential (move it to a password "
                               "manager and supersede, or accept with: "
                               "tag <id> secret-ok)")
            if work.get("chronic") and not args.done:
                print(f"\n--- chronic push-noise ({len(work['chronic'])}) — shown "
                      "over and over, never used downstream (the floor already "
                      "quiets these; decide their fate: supersede if obsolete, "
                      "reproject if mis-scoped, or accept with: "
                      "tag <id> noise-ok) ---")
                for m in work["chronic"]:
                    print(f"#{m['id']:<5} pushed or listed {m['pushed']}x, used 0, "
                          f"pulled {m['pulls']}x ({m['kind']}"
                          f"{', ' + m['project'] if m['project'] else ''})")
                    print(f"        {one_line(m['gist'], 90)}")
            if work.get("reproject") and not args.done:
                print(f"\n--- mis-scoped memories to re-project "
                      f"({len(work['reproject'])}) — content points at a "
                      "different project (apply via: reproject --apply, "
                      "undo-able) ---")
                for m in work["reproject"]:
                    print(f"#{m['id']:<5} {m['current'] or '(none)'} -> "
                          f"{m['proposed']}  margin {m['margin']:.3f}")
                    print(f"        {one_line(m['gist'], 90)}")
            if rep.get("dials") and not args.done:
                print(f"\n--- 🎛 dial report ({len(rep['dials'])}) — evidence-"
                      "backed config suggestions; nothing flipped ---")
                for d in rep["dials"]:
                    print(f"{d['dial']} (current: {d['current']})")
                    print(f"        evidence:   {d['evidence']}")
                    print(f"        suggestion: {d['suggestion']}")
            if work["associations"] and not args.done:
                verb = "wove" if args.weave else "to weave"
                shown, backlog = (len(work["associations"]),
                                  (work.get("pair_totals") or {}).get("associations", 0))
                more = (f" of {backlog}, best first — rerun to continue"
                        if backlog > shown else "")
                print(f"\n--- new connections {verb} ({shown}{more}) ---")
                for m in work["associations"]:
                    arrow = "<->" if args.weave else "<- ?->"
                    print(f"#{m['ids'][0]} {arrow} #{m['ids'][1]} cos {m['cosine']:.2f} "
                          f"({m['kinds'][0]}/{m['kinds'][1]})")
                    for g in m["gists"]:
                        print(f"        {one_line(g, 90)}")
            if work["merges"] and not args.done:
                print(f"\n--- near-duplicates to merge ({len(work['merges'])}) ---")
                for m in work["merges"]:
                    print(f"#{m['ids'][0]} + #{m['ids'][1]} cos {m['cosine']:.2f} ({m['kind']})")
                    for g in m["gists"]:
                        print(f"        {one_line(g, 90)}")
            if work["distill"] and not args.done:
                print(f"\n--- sessions to distill ({len(work['distill'])}) ---")
                _print_some(work["distill"], lambda d: f"eff {d['eff_salience']:.2f} "
                                                       f" {one_line(d['gist'], 90)}")
            if work["gists"] and not args.done:
                print(f"\n--- gists to tidy ({len(work['gists'])}) ---")
                _print_some(work["gists"],
                            lambda g: f"{g['problem']}: {one_line(g['gist'], 90)}")
            if work.get("topicless") and not args.done:
                tl = work["topicless"]
                n_sug = sum(1 for t in tl if t["suggest"])
                print(f"\n--- untagged memories ({len(tl)}, {n_sug} with a "
                      f"suggestion) — `tag <id> <name>`, `untag` to undo ---")
                for t in tl[:10]:
                    sug = ", ".join(t["suggest"]) or "(no suggestion)"
                    print(f"#{t['id']:<5} suggest: {sug}   {one_line(t['gist'], 55)}")
                if len(tl) > 10:
                    print(f"      … and {len(tl) - 10} more")

    elif args.cmd == "irrelevant":
        if args.retract is not None:
            target = stores[-1][1] if (args.ref == "shared" and len(stores) > 1) else store
            try:
                target.retract_feedback(args.retract)
            except FrozenStoreError as e:
                print(f"refused: {e}", file=sys.stderr)
                return 1
            print(f"feedback {args.retract} retracted (kept; re-mark to reactivate)")
        elif args.list_feedback:
            target, mem_id = store, None
            if args.ref:
                target, inner = resolve_ref(stores, args.ref)
                mem = target.show(inner, reinforce=False)
                if mem is None:
                    print(f"no memory: {args.ref}", file=sys.stderr)
                    return 1
                mem_id = mem["id"]
            rows = target.list_feedback(mem_id)
            if args.json:
                print(json.dumps(rows, indent=2, default=str))
            elif not rows:
                print("(no feedback)")
            for f in rows if not args.json else []:
                state = " [retracted]" if f["retracted"] else ""
                print(f"{f['id']:>4}  #{f['memory_id']}{state}  "
                      f"irrelevant to: {f['query']!r}  ({one_line(f['gist'], 50)})")
        else:
            if not args.ref or not args.query:
                p.error("irrelevant needs <ref> <query> (or --list / --retract)")
            target, inner = resolve_ref(stores, args.ref)
            mem = target.show(inner, reinforce=False)
            if mem is None:
                print(f"no memory: {args.ref}", file=sys.stderr)
                return 1
            try:
                fid = target.mark_irrelevant(mem["id"], args.query)
            except FrozenStoreError as e:
                print(f"refused: {e}", file=sys.stderr)
                return 1
            print(f"#{mem['id']} downweighted for queries like {args.query!r} "
                  f"(feedback {fid}; `irrelevant --retract {fid}` to undo)")

    elif args.cmd == "helpful":
        target, inner = resolve_ref(stores, args.ref)
        try:
            m = target.mark_helpful(inner)
        except ValueError:
            print(f"no memory: {args.ref}", file=sys.stderr)
            return 1
        except FrozenStoreError as e:
            print(f"refused: {e}", file=sys.stderr)
            return 1
        print(f"#{m['id']} endorsed (helpful x{m['helpful_count']}) — "
              f"ranks higher everywhere, reinforced against staleness")

    elif args.cmd == "tag":
        if not store.conn.execute("SELECT 1 FROM memory WHERE id = ?",
                                  (args.memory_id,)).fetchone():
            print(f"no memory #{args.memory_id}", file=sys.stderr)
            return 1
        try:
            store.tag(args.memory_id, args.topic)
        except FrozenStoreError as e:
            print(f"refused: {e}", file=sys.stderr)
            return 1
        print(f"#{args.memory_id} tagged '{args.topic}'")

    elif args.cmd == "untag":
        try:
            removed = store.untag(args.memory_id, args.topic)
        except FrozenStoreError as e:
            print(f"refused: {e}", file=sys.stderr)
            return 1
        if not removed:
            print(f"#{args.memory_id} does not carry '{args.topic}'",
                  file=sys.stderr)
            return 1
        print(f"#{args.memory_id} untagged '{args.topic}'")

    elif args.cmd == "set-gist":
        target, ref = resolve_ref(stores, args.ref)
        mem = target.show(ref, reinforce=False)
        if mem is None:
            print(f"no memory: {args.ref}", file=sys.stderr)
            return 1
        try:
            target.set_gist(mem["id"], args.gist)
        except FrozenStoreError as e:
            print(f"refused: {e}", file=sys.stderr)
            return 1
        print(f"#{mem['id']} gist rewritten (re-embedded in place; without an "
              f"embedder the stale vector drops and backfill heals it later)")

    elif args.cmd == "tier":
        from .tiers import tier_down, tier_status
        if args.action == "down":
            print(json.dumps(tier_down(store, dry_run=args.dry_run), indent=2))
        else:
            print(json.dumps(tier_status(store), indent=2))

    elif args.cmd == "eval":
        from .evals import format_report, load_history, record_run, run
        if store.conn.execute("SELECT count(*) c FROM memory").fetchone()["c"] == 0:
            print(f"eval: store {args.db or default_db_path()} has 0 memories — "
                  f"every case would falsely score 0%, which looks like a total "
                  f"regression but is just an empty store. Point at a populated "
                  f"one with a PRE-subcommand flag: "
                  f"fornixdb --db <path> eval {args.golden}  (or set $FORNIXDB_DB).",
                  file=sys.stderr)
            return 2
        report = run(store, args.golden,
                     embedder=False if args.keyword_only else None)
        if args.json:
            print(json.dumps(report, indent=2, default=str))
        else:
            print(format_report(report, verbose=args.verbose))
        if args.record:
            prev = load_history(args.record)
            rec = record_run(report, args.record, store=store)
            msg = (f"recorded to {args.record}: hit@1 {rec['hit@1']:.0%} "
                   f"hit@k {rec['hit@k']:.0%} MRR {rec['mrr']:.3f} "
                   f"drift {rec['drift']}")
            if prev:
                p = prev[-1]
                msg += f"  (prev {p['when'][:10]}: hit@1 {p['hit@1']:.0%} MRR {p['mrr']:.3f})"
            print(msg, file=sys.stderr)
        if args.min_hitk is not None and report["hit@k"] < args.min_hitk:
            print(f"FAIL: hit@k {report['hit@k']} < required {args.min_hitk}",
                  file=sys.stderr)
            return 1
        if args.max_drift is not None and len(report["drift"]) > args.max_drift:
            print(f"FAIL: {len(report['drift'])} rank1 case(s) drifted "
                  f"> allowed {args.max_drift}", file=sys.stderr)
            return 1
        if args.max_leaks is not None and len(report["abstain_leaks"]) > args.max_leaks:
            print(f"FAIL: {len(report['abstain_leaks'])} abstain case(s) leaked "
                  f"> allowed {args.max_leaks}", file=sys.stderr)
            return 1

    elif args.cmd == "answer-eval":
        from .answer_eval import (default_answerer, format_report as fmt_ans,
                                  load_history, record_run, run as run_ans)
        if store.conn.execute("SELECT count(*) c FROM memory").fetchone()["c"] == 0:
            print(f"answer-eval: store {args.db or default_db_path()} has 0 "
                  f"memories — every case would falsely score 0%. Point at a "
                  f"populated store with a PRE-subcommand flag: "
                  f"fornixdb --db <path> answer-eval {args.golden}  "
                  f"(or set $FORNIXDB_DB).", file=sys.stderr)
            return 2
        answerer = default_answerer(args.model)
        report = run_ans(store, args.golden, answerer,
                         embedder=False if args.keyword_only else None)
        if args.json:
            print(json.dumps(report, indent=2, default=str))
        else:
            print(fmt_ans(report, verbose=args.verbose))
        if args.record:
            prev = load_history(args.record)
            rec = record_run(report, args.record, store=store)
            msg = (f"recorded to {args.record}: lift {rec['lift']:.0%} "
                   f"A-correct {rec['a_correct']} B-correct {rec['b_correct']} "
                   f"regressions {rec['regressions']}")
            if prev:
                pr = prev[-1]
                msg += f"  (prev {pr['when'][:10]}: lift {pr['lift']:.0%})"
            print(msg, file=sys.stderr)
        if args.min_lift is not None and report["lift"] < args.min_lift:
            print(f"FAIL: lift {report['lift']} < required {args.min_lift}",
                  file=sys.stderr)
            return 1
        if args.max_regress is not None and len(report["regressions"]) > args.max_regress:
            print(f"FAIL: {len(report['regressions'])} regression(s) "
                  f"> allowed {args.max_regress}", file=sys.stderr)
            return 1

    elif args.cmd == "benefit":
        from .benefit import (coverage, format_report as fmt_benefit,
                              golden_marginal, scan_flat_baseline)
        cap = args.cap_chars or 24_400
        baseline = scan_flat_baseline(args.memory_md, args.memory_dir, cap)
        cov = coverage(store, baseline)
        gold = golden_marginal(store, baseline, args.golden) if args.golden else None
        if args.json:
            print(json.dumps({"coverage": cov, "golden": gold}, indent=2, default=str))
        else:
            print(fmt_benefit(cov, gold))

    elif args.cmd == "budget":
        from .budget import enforce, shrink, status as budget_status
        if args.action == "shrink":
            if args.mb is None:
                p.error("budget shrink needs a target: budget shrink <MB>")
            try:
                print(json.dumps(shrink(store, args.mb, dry_run=args.dry_run),
                                 indent=2))
            except (FrozenStoreError, ValueError) as e:
                print(f"refused: {e}", file=sys.stderr)
                return 1
        elif args.action == "enforce":
            print(json.dumps(enforce(store, dry_run=args.dry_run), indent=2))
        else:
            print(json.dumps(budget_status(store), indent=2))

    elif args.cmd == "configure":
        from .wizard import run_configure
        label = args.db or str(default_db_path())
        try:
            run_configure(store, db_label=label,
                          db_path=Path(label).expanduser())
        except (FrozenStoreError, ValueError) as e:
            print(f"refused: {e}", file=sys.stderr)
            return 1

    elif args.cmd == "level":
        from . import levels
        target = stores[-1][1] if (args.shared and len(stores) > 1) else store
        if args.level is None:
            rung, _ = levels.current_rung(target)
            print(f"--- operating levels (current rung: {rung}) ---")
            print(levels.format_ladder(target))
            print("\nset a rung: `level L3`   toggle one: `level L4 off`")
        else:
            try:
                if args.state is None:
                    print(levels.set_rung(target, args.level))
                else:
                    print(levels.toggle(target, args.level, args.state == "on"))
            except ValueError as e:
                print(f"refused: {e}", file=sys.stderr)
                return 1
            print(levels.format_ladder(target))

    elif args.cmd == "config":
        target = stores[-1][1] if (args.shared and len(stores) > 1) else store
        if args.key is None:
            from . import levels
            from .doctor import (CONFIG_DEFAULTS, config_overview, format_config,
                                 format_suggested, suggested_settings)
            print("--- current settings (read-only view; nothing changed) ---")
            print(format_config(config_overview(target), CONFIG_DEFAULTS))
            print("\n--- operating-levels ladder (`level` to change) ---")
            print(levels.format_ladder(target))
            print("\n--- suggested defaults ('SET' = not yet applied; "
                  "`doctor --apply-suggested` to apply) ---")
            print(format_suggested(suggested_settings(target)))
        elif args.value is None:
            print(get_config(target, args.key) or "(unset)")
        else:
            try:
                set_config(target, args.key, args.value)
            except ValueError as e:
                print(f"refused: {e}", file=sys.stderr)
                return 1
            shown = get_config(target, args.key)   # post-normalization truth
            hint = CAPTURE_MODE_HELP.get(args.value, "")
            print(f"{args.key} = {shown if shown is not None else '(unset)'}"
                  + (f"  ({hint})" if hint else ""))

    elif args.cmd == "doctor":
        from .doctor import (apply_suggested, diagnose, format_diagnose,
                             format_suggested, suggested_settings)
        print("--- health ---")
        print(format_diagnose(diagnose(store)))
        print("\n--- suggested defaults ---")
        print(format_suggested(suggested_settings(store)))
        if args.apply_suggested:
            try:
                applied = apply_suggested(store)
            except FrozenStoreError as e:
                print(f"refused: {e}", file=sys.stderr)
                return 1
            print("\n--- applied ---")
            print("\n".join(applied) if applied
                  else "(nothing to apply — all suggestions already satisfied)")

    elif args.cmd == "ingest":
        from .adapters.native_memory import (auto_background_enabled, ingest,
                                             ingest_mode, native_dir,
                                             set_ingest_mode, set_native_dir)
        if args.mode:
            print(set_ingest_mode(store, args.mode))
        if args.dir:
            print(set_native_dir(store, args.dir))
        if args.run:
            r = ingest(store)
            print(f"ingested from {r['dir']} — imported {r['imported']}, "
                  f"skipped {r['skipped']}, links {r['links']}"
                  + (f", filed {r['filed']} earlier row(s) under their project"
                     if r.get("filed") else "") if r.get("ok")
                  else r["reason"])
        mode = ingest_mode(store)
        d = native_dir(store) or "(unset)"
        bg = "ON" if (auto_background_enabled(store) and native_dir(store)) else "off"
        print(f"\ningest_mode = {mode}  |  native_dir = {d}  |  "
              f"background native ingest: {bg}")
        if mode == "explicit":
            print("explicit: NO background automation (no auto-ingest, no passive "
                  "session capture). FornixDB runs only on deliberate "
                  "remember/recall/`ingest --run`.")
        else:
            print(f"{mode}: native ingest + passive session capture run on the "
                  "session-end hook. `ingest --mode explicit` turns ALL background "
                  "off; set a directory with `ingest --dir <path>`.")

    elif args.cmd == "embed":
        from .vectors import backfill, get_default_embedder
        emb = get_default_embedder()
        if emb is None:
            print("no embedder available — pip install model2vec (see README)",
                  file=sys.stderr)
            return 1
        if args.refresh_senses:
            from .vectors import refresh_senses
            n = refresh_senses(store, emb, batch=args.batch)
            print(f"re-embedded {n} sense-capture memories ({emb.name})")
        else:
            n = backfill(store, emb, batch=args.batch)
            print(f"embedded {n} memories ({emb.name})")

    elif args.cmd == "timeline":
        if args.since or args.until:
            start = _time_bound(p, args.since, "since") if args.since else "0000"
            end = _time_bound(p, args.until, "until") if args.until else clock.now().isoformat()
        elif args.when:
            try:
                s, e = parse_when(args.when)
            except ValueError as err:
                p.error(str(err))
            start, end = s.isoformat(), e.isoformat()
        else:       # `timeline --project x`, as `brief` suggests: the latest --limit
            start, end = "0000", clock.now().isoformat()
        rows = multi_timeline(stores, start, end, kind=args.kind,
                              project=args.project, limit=args.limit,
                              topics=args.topic, exclude_topics=args.exclude_topic,
                              current=args.current)
        _print_rows(rows, args.json, args.max_chars)
        if not rows:
            _project_hint(stores, args.project)

    elif args.cmd == "show":
        target, ref, note = _server_aware_ref(stores, args.ref)
        mem = target.show(ref, reinforce=not args.no_reinforce)
        if mem is None:
            return _miss(target, stores, args, "show",
                         (["--json"] if args.json else [])
                         + (["--no-reinforce"] if args.no_reinforce else []))
        if note:
            print(f"note: {note}", file=sys.stderr)
        if args.json:
            print(json.dumps(mem, indent=2, default=str))
        else:
            print(_fmt_gist_line(mem))
            if mem.get("name"):
                print(f"name:     {one_line(mem['name'])}")
            print(f"event:    {mem['event_time']}"
                  + (f" → {mem['event_time_end']}" if mem.get("event_time_end") else ""))
            print(f"recorded: {mem['recorded_time']}   salience: {mem['salience']:.2f}"
                  f"   recalls: {mem['recall_count']}")
            if mem.get("topics"):
                print(f"topics:   {one_line(', '.join(mem['topics']))}")
            if mem.get("superseded_by"):
                print(f"SUPERSEDED by #{mem['superseded_by']} at {mem['superseded_time']}")
            for ln in mem.get("links", []):
                print(f"  {ln['relation']} → #{ln['related_id']}: {one_line(ln['related_gist'], 70)}")
            if mem.get("detail_note"):
                print(f"({mem['detail_note']})")
            if mem.get("detail"):
                print("-" * 60)
                print(mem["detail"])

    elif args.cmd == "projects":
        if args.normalize:
            res = store.normalize_projects(apply=args.apply)
            if args.json:
                print(json.dumps(res, indent=2, default=str))
            elif not res["changes"]:
                print("--- every project label is already canonical; nothing to do ---")
            else:
                verb = "REWROTE" if res["applied"] else "would rewrite"
                print(f"--- {verb} {len(res['changes'])} label(s): "
                      f"{res['memories']} memories, {res['sessions']} sessions ---")
                for c in res["changes"]:
                    print(f"  {c['from']!r} -> {c['to']!r}"
                          f"   ({c['memories']} mem, {c['sessions']} ses)")
                if not res["applied"]:
                    print("--- DRY RUN. re-run with --apply to write. back up first: "
                          "the old label is not kept ---")
        else:
            rows = store.project_labels()
            if args.json:
                print(json.dumps(rows, indent=2, default=str))
            elif not rows:
                print("--- no project labels in this store ---")
            else:
                variants = sum(1 for r in rows if r["canonical"] != r["label"])
                print(f"--- {len(rows)} project label(s)"
                      + (f", {variants} of them a variant spelling" if variants else "")
                      + " ---")
                for r in rows:
                    mark = "" if r["canonical"] == r["label"] else f"  -> {r['canonical']}"
                    print(f"  {r['label']:<32} {r['memories']:>5}{mark}")
                if variants:
                    print("--- `projects --normalize` to preview the fold; "
                          "`config project_aliases` declares non-obvious merges ---")

    elif args.cmd == "lineage":
        target, ref, note = _server_aware_ref(stores, args.ref)
        chain = target.lineage(ref, depth=args.depth)
        if not chain:
            return _miss(target, stores, args, "lineage",
                         (["--json"] if args.json else [])
                         + ["--depth", str(args.depth)])
        if note:
            print(f"note: {note}", file=sys.stderr)
        if args.json:
            print(json.dumps(chain, indent=2, default=str))
        else:
            tip = chain[0]
            print(f"--- lineage of #{tip['id']}"
                  + (f" ({tip['name']})" if tip.get("name") else "")
                  + f" — {len(chain)} edition{'s' if len(chain) != 1 else ''}, "
                    "newest first ---")
            for m in chain:
                mark = "*" if m["superseded_time"] is None else " "
                sib = (f"  (+{m['merged_siblings']} merged)"
                       if m.get("merged_siblings") else "")
                proj = f"({m['project']}) " if m.get("project") else ""
                print(f" {mark}#{m['id']:<5} {(m['event_time'] or '')[:10]}  {proj}"
                      f"{one_line(m.get('gist'), 96)}{sib}")
            if len(chain) == args.depth:
                print(f"--- stopped at --depth {args.depth}; "
                      "raise it to walk further back ---")
            print("--- '*' = current edition; `show <id>` for the detail of any of them ---")

    elif args.cmd == "supersede":
        try:
            args.old_id, args.new_id = (_mem_id(store, args.old_id),
                                        _mem_id(store, args.new_id))
            store.supersede(args.old_id, args.new_id)
        except (FrozenStoreError, ValueError) as e:
            print(f"refused: {e}", file=sys.stderr)
            return 1
        print(f"#{args.old_id} superseded by #{args.new_id} (kept, tombstoned)")

    elif args.cmd == "restore":
        try:
            r = store.restore(args.ref)
        except (FrozenStoreError, ValueError) as e:
            print(f"refused: {e}", file=sys.stderr)
            return 1
        print(f"#{r['restored']} is back as #{r['id']} (the old row stays as history)")
        if r["successor"]:
            print(f"  #{r['successor']}, which had replaced it, is still live too; "
                  f"if that one is wrong: `supersede {r['successor']} {r['id']}`")

    elif args.cmd == "link":
        try:
            args.memory_id, args.related_id = (_mem_id(store, args.memory_id),
                                               _mem_id(store, args.related_id))
            store.link(args.memory_id, args.related_id, args.relation)
        except (FrozenStoreError, ValueError) as e:
            print(f"refused: {e}", file=sys.stderr)
            return 1
        print(f"#{args.memory_id} {args.relation} #{args.related_id}")

    elif args.cmd == "unlink":
        try:
            args.memory_id, args.related_id = (_mem_id(store, args.memory_id),
                                               _mem_id(store, args.related_id))
            relation = store.unlink(args.memory_id, args.related_id, args.relation)
        except (FrozenStoreError, ValueError) as e:
            print(f"not unlinked: {e}", file=sys.stderr)
            return 1
        print(f"#{args.memory_id} no longer {relation} #{args.related_id}")

    elif args.cmd == "jot":
        try:
            cid = store.jot(args.note)
        except FrozenStoreError as e:
            print(f"refused: {e}", file=sys.stderr)
            return 1
        print(f"jotted [{cid}] — {len(store.candidates())} pending "
              "(`fornixdb candidates` to review)")

    elif args.cmd == "candidates":
        if args.clear:
            print(f"discarded all {store.discard_candidates()} pending")
        elif args.discard:
            print(f"discarded {store.discard_candidates(ids=args.discard)}")
        rows = store.candidates()
        if not rows:
            print("no pending candidates")
        else:
            print(f"{len(rows)} pending (promote a keeper with `store`, then "
                  "`candidates --discard <id>` or `--clear`):")
            for r in rows:
                print(f"  [{r['id']}] {r['note'][:100]}")

    elif args.cmd == "feel":
        import subprocess

        from . import senses

        def _commit_line(mid, gist):
            if args.json:
                print(json.dumps({"id": mid, "gist": gist}))
            else:
                print(f"#{mid}  {gist}")

        # A literal reading works on any platform; no arg falls back to the
        # Mac battery adapter (pmset), which only exists on a Mac.
        if not args.live and args.reading is not None:
            gist = senses.feel_gist(args.sensor, args.reading)
            mid = senses.feel(store, args.reading, sensor=args.sensor,
                              gist=gist, project=args.project)
            _commit_line(mid, gist)
            return 0

        from .adapters import mac_proprioception as mp
        try:
            if not args.live:
                # drop unknown (None) fields so the gist stays clean
                reading = {k: v for k, v in mp.read_battery().items()
                           if v is not None}
                gist = senses.feel_gist(args.sensor, reading)
                mid = senses.feel(store, reading, sensor=args.sensor,
                                  gist=gist, project=args.project)
                _commit_line(mid, gist)
                return 0
        except (FileNotFoundError, OSError, subprocess.SubprocessError) as e:
            p.error(f"feel: could not read the battery ({e}) — on a non-Mac, "
                    f"pass a reading string: fornixdb feel \"...\" --sensor NAME")

        from . import feelloop
        seen: list = []

        def _on(ev):
            seen.append(ev)
            print(f"  #{ev.memory_id:<5} {ev.reason:<9} {one_line(ev.gist)}")

        dbrow = store.conn.execute("PRAGMA database_list").fetchone()
        dbfile = (dbrow[2] if dbrow and dbrow[2] else "in-memory store")
        print(f"feel: watching '{args.sensor}' for {args.seconds:.0f}s "
              f"(sampling every {args.interval:.0f}s; Ctrl-C to stop). "
              f"Committing to {dbfile}")
        frames = mp.battery_frames(interval_seconds=args.interval,
                                   percent_step=args.percent_step)
        try:
            feelloop.run_feel(store, frames, sensor=args.sensor,
                              heartbeat_seconds=args.heartbeat,
                              max_seconds=args.seconds, project=args.project,
                              on_commit=_on)
        except KeyboardInterrupt:
            print()
        print(f"{len(seen)} memories committed.")
        return 0

    elif args.cmd == "watch":
        from . import senses

        seen = []

        def _on(ev):
            seen.append(ev)
            if args.json:
                print(json.dumps({"id": ev.memory_id, "reason": ev.reason,
                                  "gist": ev.gist}))
            else:
                span = f"{ev.t_start:.1f}->{ev.t_end:.1f}s"
                print(f"  #{ev.memory_id:<5} {ev.reason:<9} {span:<16} {one_line(ev.gist)}")

        if not args.json:
            dbrow = store.conn.execute("PRAGMA database_list").fetchone()
            dbfile = dbrow[2] if dbrow and dbrow[2] else "in-memory store"
            print(f"watch: source '{args.source}' for {args.seconds:.0f}s "
                  f"(Ctrl-C to stop). Committing to {dbfile}")
            if args.source == "camera":
                print("  camera: macOS prompts for permission on first open; "
                      "the green light is on while capturing.")
        try:
            senses.watch(store, args.source, rate_hz=args.rate,
                         window_seconds=args.window, threshold=args.threshold,
                         max_seconds=args.seconds, max_commits=args.max_commits,
                         project=args.project, on_commit=_on)
        except KeyboardInterrupt:
            print()
        except (ImportError, FileNotFoundError, RuntimeError) as e:
            p.error(f"watch: {e}")
        print(f"{len(seen)} memories committed.")
        return 0

    elif args.cmd == "recaption":
        from . import recaption

        pend = recaption.pending_captions(store, limit=args.limit)
        if args.dry_run:
            if args.json:
                print(json.dumps([{"id": m, "gist": g, "keyframe": k}
                                  for m, g, k in pend]))
            else:
                print(f"{len(pend)} keyframe(s) await a caption:")
                for mid, _, k in pend:
                    print(f"  #{mid:<5} {k}")
            return 0
        if not pend:
            print("no watch keyframes await a caption.")
            return 0

        try:
            from .adapters import mac_vision
            captioner = (mac_vision.vlm_captioner(args.model) if args.model
                         else mac_vision.vlm_captioner())
        except (ImportError, RuntimeError) as e:
            p.error(f"recaption: {e}")

        def _on(mid, old, cap):
            if args.json:
                print(json.dumps({"id": mid, "old": old, "caption": cap}))
            else:
                print(f"  #{mid:<5} {cap}")

        if not args.json:
            print(f"captioning {len(pend)} keyframe(s) with a local VLM…")
        applied = recaption.recaption(store, captioner, limit=args.limit,
                                      on_caption=_on)
        print(f"{len(applied)} caption(s) written.")
        return 0

    elif args.cmd == "look":
        from . import senses
        try:
            from .adapters import mac_vision
            captioner = (mac_vision.vlm_captioner(args.model) if args.model
                         else mac_vision.vlm_captioner())
            caption = senses.glance(
                store, args.source, captioner, remember=args.remember,
                keep_keyframe=args.keep_keyframe, project=args.project)
        except (ImportError, FileNotFoundError, RuntimeError) as e:
            p.error(f"look: {e}")
        if args.json:
            print(json.dumps({"source": args.source, "caption": caption,
                              "remembered": args.remember}))
        else:
            print(caption or "(nothing to describe)")
        return 0

    elif args.cmd in ("serve", "server"):
        return _server_cmd(args)

    elif args.cmd == "merge":
        from .merge import merge_stores
        if args.shared:
            if len(stores) < 2:
                print("merge: no shared tier is open (--no-shared?)", file=sys.stderr)
                return 2
            target, tname = stores[-1][1], str(shared_db_path())
        else:
            target, tname = store, str(args.db or default_db_path())
        rep = merge_stores(args.source, target.conn, label=args.label,
                           dry_run=args.dry_run, target_name=tname)
        print("\n".join(rep.lines()))

    elif args.cmd == "secrets-scan":
        from .secrets_scan import scan
        rows = scan(store.conn, include_superseded=not args.current_only)
        if args.json:
            print(json.dumps(rows, indent=2))
        elif not rows:
            print("No memory looks like it holds a credential. (This looks for the common "
                  "ways one is written; it can't promise that there is none.)")
        else:
            _print_secrets(rows, "— review each; nothing was changed. Accept a "
                                 "reviewed row with: tag <id> secret-ok")
        return 0

    elif args.cmd == "push":
        return _push_cmd(args, store, stores)

    elif args.cmd == "remote":
        return _remote_cmd(args)

    elif args.cmd == "sync":
        return _sync_cmd(args, store)

    elif args.cmd == "usage":
        from .budget import machine_usage
        from .db import forget_store, unforget_store
        for path, fn, verb in ((args.forget, forget_store, "forgotten"),
                               (args.unforget, unforget_store, "counted again")):
            if path:
                changed = fn(path)
                p_ = Path(path).expanduser()
                print(f"{p_} {verb}." if changed
                      else f"{p_} was already {verb}; nothing changed.")
                if not p_.exists():
                    print("  note: no file there now — the entry is recorded "
                          "anyway, so a store that reappears stays excluded.")
        u = machine_usage()
        if args.json:
            print(json.dumps(u, indent=2))
        else:
            for st in u["stores"]:
                mems = f"{st['memories']} memories" if st["memories"] is not None else "?"
                print(f"{st['label']:<24} {st['mb']:>8.3f} MB  ({mems})  {st['path']}")
            cap = (f"  (machine cap {u['machine_budget_mb']} MB, policy "
                   f"'{u['machine_policy']}'"
                   + (", OVER" if u["over_budget"] else "") + ")"
                   if u["machine_budget_mb"] else "  (no machine-wide cap)")
            print(f"{'TOTAL':<24} {u['total_mb']:>8.3f} MB{cap}")
            if u.get("forgotten"):
                print(f"not counted ({len(u['forgotten'])} forgotten): "
                      f"{', '.join(u['forgotten'])}")
            if u.get("machine_budget_defaulted"):
                print("note: the machine cap is the INSTALL DEFAULT (20% of "
                      "free disk, max 2 GB) — review it: "
                      "`config machine_budget_mb <MB> --shared` (or 'off')")

    elif args.cmd == "tokens":
        if args.billed:
            from .billed import format_report, report
            r = report(store, source=(args.transcripts or None),
                       since_days=args.since_days)
        else:
            from .tokens import format_report, report
            r = report(store)
        print(json.dumps(r, indent=2, default=str) if args.json
              else format_report(r))

    elif args.cmd == "value":
        from . import value
        r = value.report(store,
                         transcripts=transcripts_source(store, args.transcripts),
                         memory_md=args.memory_md, memory_dir=args.memory_dir)
        print(json.dumps(r, indent=2, default=str) if args.json
              else value.format_report(r))

    elif args.cmd == "tools":
        import json as _json

        from .adapters.mcp_server import (TOOLS, active_tools, set_tool_enabled,
                                          tool_tier, tools_disabled)
        from .tokens import estimate_tokens
        if args.profile == "full":
            for t in TOOLS:
                set_tool_enabled(store, t["name"], True)
            print("profile 'full' — all tools enabled")
        elif args.profile == "minimal":
            for t in TOOLS:
                set_tool_enabled(store, t["name"], False)  # core ignores disable
            print("profile 'minimal' — core tools only")
        elif args.action in ("enable", "disable"):
            if not args.name:
                p.error(f"`tools {args.action}` needs a tool name")
            print(set_tool_enabled(store, args.name, args.action == "enable"))

        off = tools_disabled(store)
        active = active_tools(store)
        active_tok = estimate_tokens(_json.dumps(active))
        all_tok = estimate_tokens(_json.dumps(TOOLS))
        print(f"\nMCP tools for this store — {len(active)}/{len(TOOLS)} advertised "
              f"(~{active_tok} of ~{all_tok} tok):\n")
        for t in TOOLS:
            name = t["name"]
            on = name not in off
            tier = tool_tier(name)
            cost = estimate_tokens(_json.dumps(t))
            mark = "on " if on else "OFF"
            lock = {"core": "core", "sense": "sns "}.get(tier, "opt ")
            if args.full:
                print(f"  [{mark}] {lock} ~{cost:>3}t  {name}")
                print(f"          {t['description']}")
            else:
                desc = (t["description"][:54] + "…") if len(t["description"]) > 55 \
                    else t["description"]
                print(f"  [{mark}] {lock} ~{cost:>3}t  {name:<16} {desc}")
        print("\nMemory tools are ON by default; the live senses ('sns' — look / "
              "feel / see / recaption) are OFF until you opt in, since they reach "
              "a camera / the battery / a local model:\n  fornixdb tools enable "
              "<name>    (turn a sense on)\n  fornixdb tools disable <name>   "
              "(trim an optional tool)\n  fornixdb tools --profile minimal\n"
              "Core tools cannot be disabled. There is no universal token limit — "
              "but some devices (small on-device models) have little prompt space, "
              "so trimming may be REQUIRED there. Changes take effect on the next "
              "MCP session/restart.")

    elif args.cmd == "topics":
        rows = store.conn.execute(
            """SELECT t.name, count(mt.memory_id) c FROM topic t
               LEFT JOIN memory_topic mt ON mt.topic_id = t.id
               GROUP BY t.id ORDER BY c DESC""".strip()
        ).fetchall()
        for r in rows:
            print(f"{r['c']:>5}  {r['name']}")

    elif args.cmd == "stats":
        print(json.dumps(store.stats(), indent=2, default=str))

    elif args.cmd == "field":
        from .field import format_field_debug
        lit = {int(x) for x in (args.lit or "").split(",") if x.strip().isdigit()}
        print(format_field_debug(store, args.thought,
                                 active_project=args.project, episode_ids=lit))

    elif args.cmd == "meta-gc":
        from .consolidate import meta_gc
        res = meta_gc(store, keep_days=args.keep_days, apply=args.apply)
        if args.json:
            print(json.dumps(res, indent=2, default=str))
            return 0
        print(f"per-session bookkeeping keys: {res['session_scoped']}  "
              f"(collectable: {len(res['collectable'])}, "
              f"live or not yet ended: {res['live_or_unrecorded']})")
        print(f"  cutoff: sessions ended before {res['cutoff'][:10]}")
        if not res["collectable"]:
            print("nothing to collect.")
        elif args.apply:
            print(f"collected {res['deleted']} key(s). No memory was touched.")
        else:
            print("(dry run — pass --apply to write. These are bookkeeping "
                  "keys, not memories and not configuration.)")

    elif args.cmd == "field-stats":
        from .field import field_log_path_for
        from .field_stats import format_report, load_beats, summarize
        path = args.log or field_log_path_for(store)
        summary = summarize(load_beats(path, args.since_days))
        summary["since_days"] = args.since_days
        if args.json:
            summary["log_path"] = str(path) if path else None
            print(json.dumps(summary, indent=2))
        else:
            print(format_report(summary, str(path) if path else None))

    elif args.cmd == "floor-stats":
        from .floor_stats import (PULL_CHANNELS, channels_for, format_report,
                                  load_records, outcomes_from_store, summarize)
        from .proactive import floor_log_path_for
        path = args.log or floor_log_path_for(store)
        channels = channels_for(args.channel)
        records = load_records(path, args.since_days, channels)
        pull_ids = {r.get("id") for r in records if r.get("decision") == "surfaced"
                    and r.get("channel") in PULL_CHANNELS}
        push_ids = {r.get("id") for r in records if r.get("decision") == "surfaced"
                    and r.get("channel") not in PULL_CHANNELS}
        note = None
        if args.transcripts:
            # honest outcome: was each delivery actually referenced downstream,
            # from the transcripts — not the lifetime-recall_count proxy. Pushes
            # are labeled from push counts, pulls from pull counts.
            from .usefulness_scan import outcomes_from_scan, scan
            sr = scan(args.transcripts)
            outcomes = {}
            if pull_ids:
                outcomes.update(outcomes_from_scan(sr, pull=True))
            if push_ids:
                for i, o in outcomes_from_scan(sr).items():
                    if outcomes.get(i) != "useful":
                        outcomes[i] = o
        else:
            # recall_count cannot label a pull: the pull itself increments it,
            # so every pulled row would read "useful". Only pushes get the proxy.
            outcomes = outcomes_from_store(store, push_ids)
            if any(r.get("channel") in PULL_CHANNELS for r in records):
                note = ("(pull rows need --transcripts for an outcome join — "
                        "recall_count counts the pull itself)")
        summary = summarize(records, outcomes)
        summary["channels"] = args.channel
        if note and "outcome" not in summary:
            summary["outcome_note"] = note
        summary["log_path"] = str(path) if path else None
        summary["outcome_source"] = "transcripts" if args.transcripts else "store_counts"
        summary["since_days"] = args.since_days

        if args.json:
            print(json.dumps(summary, indent=2, default=str))
        else:
            print(format_report(summary))

    elif args.cmd == "usefulness-scan":
        from .usefulness_scan import format_report as us_report
        from .usefulness_scan import referenced_counts_from_scan, scan
        if args.apply and args.since_days is not None:
            print("--apply writes use-credits as an ABSOLUTE set; applying a "
                  "windowed scan would erase credit earned outside the window. "
                  "Run --apply without --since-days.")
            return 2
        us_src = transcripts_source(store, args.transcripts)
        if us_src is None:
            print("transcript scanning is off (env FORNIXDB_TRANSCRIPTS or "
                  "transcripts_path) — pass --transcripts PATH to scan anyway.")
            return 0
        result = scan(us_src, since_days=args.since_days)
        if args.apply:
            counts = referenced_counts_from_scan(result)
            credited = store.record_referenced(counts)
            result["applied"] = {"memories_scanned": len(counts), "credited": credited}
        n_suppressed = len(store.proactive_suppressed())
        result["proactive_suppressed"] = n_suppressed
        if args.json:
            print(json.dumps(result, indent=2, default=str))
        else:
            print(us_report(result))
            if args.apply:
                print(f"\napplied: use-credit written for {result['applied']['credited']} "
                      f"memory(ies) referenced downstream "
                      f"(of {result['applied']['memories_scanned']} pushed).")
            print(f"\nproactive-suppressed: {n_suppressed} memory(ies) muted from the "
                  "push channels (`fornixdb suppress --scan` to refresh, --list to see).")

    elif args.cmd == "gist-backfill":
        from .consolidate import gist_backfill
        res = gist_backfill(store, apply=args.apply, limit=args.limit)
        if args.json:
            print(json.dumps({k: v for k, v in res.items() if k != "candidates"}
                             | {"candidates": [{ck: cv for ck, cv in c.items()
                                                if ck != "detail"}
                                               for c in res["candidates"]]},
                             indent=2, default=str))
            return 0
        cands = res["candidates"]
        if not cands:
            print(f"no live gist is over {res['ceiling']} chars — nothing to tidy.")
            return 0
        waste = sum(c["old_chars"] - c["new_chars"] for c in cands)
        print(f"gists over {res['ceiling']} chars: {len(cands)}  "
              f"({waste:,} chars would move from gist to detail)")
        no_detail = sum(1 for c in cands if not c["had_detail"])
        print(f"  {no_detail} of them have NO detail today, so the split gives "
              f"`show` something to return")
        for c in cands[:max(args.show, 0)]:
            print(f"  #{c['id']:<6} {c['old_chars']:>5} -> {c['new_chars']:<4} "
                  f"{one_line(c['gist'], 70)}")
        if len(cands) > args.show:
            print(f"  … and {len(cands) - args.show} more")
        if not args.apply:
            print("(dry run — pass --apply to write. The split is lossless: "
                  "the overflow moves into detail, where `show` reads it.)")
        else:
            print(f"applied: {res['applied']} gist(s) split, "
                  f"{res['reembedded']} re-embedded.")

    elif args.cmd == "suppress":
        from . import suppress as sup
        if args.undo is not None:
            n = store.clear_proactive_suppression([args.undo], "cli_undo")
            msg = {"undo": args.undo, "cleared": n}
            print(json.dumps(msg) if args.json else
                  (f"redeemed #{args.undo} — it can push again."
                   if n else f"#{args.undo} was not suppressed; nothing to undo."))
        elif args.list_:
            rows = store.proactive_suppressed()
            if args.json:
                print(json.dumps(rows, indent=2, default=str))
            else:
                if not rows:
                    print("no memories are proactive-suppressed.")
                else:
                    print(f"proactive-suppressed memories ({len(rows)}):")
                    for r in rows:
                        print(f"  #{r['id']:<5} pushed {r['suppressed_pushed']}, "
                              f"referenced {r['suppressed_referenced']}  "
                              f"since {(r['proactive_suppressed_at'] or '')[:10]}  "
                              f"{one_line(r['gist'], 60)}")
        else:   # --scan (default)
            sup_src = transcripts_source(store, args.transcripts)
            if sup_src is None:
                print("transcript scanning is off (env FORNIXDB_TRANSCRIPTS or "
                      "transcripts_path) — pass --transcripts PATH to scan "
                      "anyway.")
                return 0
            report = sup.scan_and_apply(store, sup_src, apply=args.apply)
            if args.json:
                print(json.dumps(report, indent=2, default=str))
            else:
                print(sup.format_report(report))

    elif args.cmd == "reproject":
        from . import reproject as rp
        if args.undo:
            res = rp.undo(store)
            print(json.dumps(res) if args.json
                  else f"restored {res['restored']} project label(s).")
            return 0
        result = rp.propose(store, min_margin=args.min_margin, suspect=args.suspect)
        applied = None
        if args.apply and result["proposals"]:
            try:
                applied = rp.apply_proposals(store, result["proposals"])
            except FrozenStoreError as e:
                print(f"refused: {e}", file=sys.stderr)
                return 1
        if args.json:
            print(json.dumps({**result, "applied": applied}, indent=2, default=str))
        else:
            print(rp.format_report(result, applied=applied))

    elif args.cmd == "import-markdown":
        target = stores[-1][1] if (args.shared and len(stores) > 1) else store
        try:
            if args.frontmatter:
                from .adapters.markdown_import import import_directory
                result = import_directory(target, args.path, project=args.project)
            else:
                from .adapters.markdown_doc import import_path
                result = import_path(target, args.path, project=args.project)
        except FrozenStoreError as e:
            print(f"refused: {e}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"imported {result['imported']}, skipped {result['skipped']}, "
                  f"links {result['links']}")

    elif args.cmd == "export-markdown":
        target = stores[-1][1] if (args.shared and len(stores) > 1) else store
        from .adapters.markdown_export import (export_directory,
                                               export_document)
        sel = dict(project=args.project, kind=args.kind,
                   include_superseded=args.include_superseded, query=args.query,
                   when=args.when, since=args.since, until=args.until)
        try:
            if args.document is not None:
                out_file = args.document or str(
                    Path(args.out_dir) / "FornixDB-export.md")
                result = export_document(target, out_file, **sel)
                loc = result["file"]
            else:
                result = export_directory(target, args.out_dir,
                                          index_name=args.index_name, **sel)
                loc = result["dir"]
        except ValueError as e:           # e.g. an unreadable --when phrase
            print(f"couldn't export: {e}")
            return 2
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"exported {result['exported']} memories to {loc}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
