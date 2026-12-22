"""Lookup eval for the capability registry: does the right provider come first,
do the exact filters never leak, and does a need nothing listed can meet get
"nothing listed"?

A fixed, generic fixture: a dozen providers of mixed kinds, including two that
share a purpose with different limits, one reached only through another, one
retired and one proposed; plus twins (one super identity on two computers), a
member that is down and has a start line, and a session that is not a member.
Questions are phrased the way a session asks.

Past goals (loop 3): eight goals and twelve needs. The right past goal is
among those shown for at least 6 of 8 needs with vectors and 5 of 8 on
keywords alone; none is shown for the four that are like no goal; a failed or
wrong case that fits is shown beside a good one; and the members a lookup
returns are the same, in the same order, with and without goals.

Bars (the build plan's): right provider first in at least 8 of 10; no filter
violation at all; every nothing-listed question answered with nothing. Run it
keyword-only and with vectors; both are reported.

    python -m fornixdb.capability_eval            # with vectors when available
    FORNIXDB_VECTORS=off python -m fornixdb.capability_eval
"""

from __future__ import annotations

import sqlite3

from . import capability as cap

PROVIDERS = [
    dict(name="transcriber", kind="program", nature="fixed",
         purpose="turns recorded speech into text with timestamps",
         examples=["transcribe this meeting recording"], effect="answers",
         data_goes="computer", capabilities=["speech-to-text"]),
    dict(name="cloud-transcriber", kind="service", nature="fixed",
         purpose="fast speech to text for long audio files, run by an outside company",
         effect="answers", data_goes="outside", capabilities=["speech-to-text"]),
    dict(name="release-desk", kind="session", purpose="the release session: publishes "
         "the product's web pages and deploys to the server computer",
         good_at="web pages, deploys, installs on the server",
         effect="shared", data_goes="network", needs_ok=True,
         rules=["going live needs the owner's OK"]),
    dict(name="server-desk", kind="session", purpose="the session on the server computer: "
         "runs installs and tests there", effect="shared", data_goes="network",
         via="release-desk"),
    dict(name="monitor", kind="program", purpose="watches the computer's temperature, "
         "memory use and running jobs, and restarts a stuck job",
         good_at="restarting a stuck job, heat, memory use", effect="local",
         data_goes="computer"),
    dict(name="local-llm", kind="local-model", purpose="a local language model for "
         "scripted checks, short summaries and classification; data stays here",
         poor_at="judgment calls", effect="answers", data_goes="computer"),
    dict(name="owner", kind="person", purpose="the owner: approves publishing, spending, "
         "going live, remote models and any change to a rule",
         effect="shared", data_goes="computer"),
    dict(name="file-drop", kind="program", nature="fixed", purpose="shared folder for "
         "handing files to the server computer", effect="local", data_goes="network"),
    dict(name="hosted-memory", kind="program", nature="fixed", purpose="asks the hosted "
         "memory store what other computers and chats saved; read only",
         effect="answers", data_goes="network"),
    dict(name="translator", kind="hosted-model", purpose="translates documents between "
         "languages", examples=["put this letter into Spanish"], effect="answers",
         data_goes="outside"),
    dict(name="old-builder", kind="program", purpose="builds the app installer",
         effect="local", data_goes="computer"),                 # retired below
    dict(name="image-maker", kind="hosted-model", purpose="draws pictures and logos from "
         "a description", effect="answers", data_goes="outside"),  # stays proposed
    # twins: one super identity, a sub identity on each of two computers
    dict(name="notes-laptop", super="note-taker", purpose="keeps meeting notes and "
         "action items", effect="local", data_goes="computer",
         location=["computer=laptop", "folder=/work/notes"]),
    dict(name="notes-desktop", super="note-taker", purpose="keeps meeting notes and "
         "action items", effect="local", data_goes="computer",
         location=["computer=desktop", "folder=/work/notes"]),
    # down, with a way to start it
    dict(name="indexer", purpose="rebuilds the search index of the project folders",
         effect="local", data_goes="computer", run="on-demand",
         start_how="open a terminal in /work/index and start a session there",
         location=["computer=laptop", "folder=/work/index"]),
    # should always run, is down, and nobody keeps its computer (loop 2)
    dict(name="backup-runner", purpose="copies the project folders to the backup drive",
         effect="local", data_goes="computer", run="always",
         start_how="open a terminal in /work/backup and start a session there",
         location=["computer=laptop", "folder=/work/backup"]),
]
RETIRED = ("old-builder",)
CONFIRMED = ("transcriber", "cloud-transcriber", "release-desk", "server-desk", "monitor",
             "local-llm", "owner", "file-drop", "hosted-memory", "translator",
             "notes-laptop", "notes-desktop", "indexer", "backup-runner")

# (question, filters, expected first provider)
QUESTIONS = [
    ("who can turn a recording into text", {}, "transcriber"),
    ("transcribe an audio file without the data leaving this computer",
     {"data": "computer"}, "transcriber"),
    ("transcribe a very long audio file fast", {}, "cloud-transcriber"),
    ("who can deploy to the server computer", {}, "release-desk"),
    ("run the tests on the server computer", {}, "release-desk"),
    ("publish a change to the web pages", {}, "release-desk"),
    ("restart a stuck job", {}, "monitor"),
    ("is the computer running hot", {}, "monitor"),
    ("summarize this text locally", {"data": "computer"}, "local-llm"),
    ("classify these lines with a script", {}, "local-llm"),
    ("may I spend money on a subscription", {}, "owner"),
    ("approval to publish a release", {}, "owner"),
    ("hand a file to the server computer", {}, "file-drop"),
    ("what did the other computers save", {}, "hosted-memory"),
    ("translate a letter into Spanish", {}, "translator"),
    ("translate a document", {"data": "computer"}, None),
    ("draw a logo", {}, "image-maker"),
    ("draw a logo", {"confirmed": True}, None),
    ("speech to text", {"effect": "answers", "data": "computer"}, "transcriber"),
    ("watch the temperature", {"effect": "answers"}, None),
    ("which note taker is on the desktop", {}, "notes-desktop"),
    ("take the meeting notes", {"computer": "desktop"}, "notes-desktop"),
    ("rebuild the search index", {}, "indexer"),
]
# Twins come back as one answer, the other one with it; a member that is down
# shows how to start it; a session that is not a member is never an answer.
TWIN_QUESTION = "who keeps the meeting notes"
DOWN_QUESTION = "rebuild the search index"
# Needs nothing listed can meet. Phrased obliquely on purpose: never copy these
# into a memory (it would void them as negatives).
NOTHING = [
    "book a table at a restaurant",
    "water the plants in the garden",
    "fix the car's brakes",
    "knit a winter scarf",
    "walk the dog this evening",
]

# (goal, result by its arranger, a second opinion or None, [(member, part, outcome)])
GOALS = [
    ("monthly report with charts from the sales files", "done", None,
     [("local-llm", "summarize the sales files", "done"),
      ("indexer", "find every sales file of the month", "done")]),
    ("quarterly report with charts for the partners", "failed", None,
     [("local-llm", "write the summary page", "failed")]),
    ("put the new version of the web site live", "done", None,
     [("release-desk", "deploy the pages", "done"),
      ("server-desk", "run the tests after the install", "done"),
      ("owner", "approve going live", "done")]),
    ("transcribe the interviews and translate them into French", "partly", None,
     [("transcriber", "turn six recordings into text", "done"),
      ("translator", "translate the transcripts", "partly")]),
    ("find out why the nightly backup stopped", "done", "wrong",       # disputed
     [("monitor", "which jobs ran last night", "done"),
      ("backup-runner", "read its own log", "done")]),
    ("move the photo archive to the new drive", "dropped", None,
     [("file-drop", "hand the archive over", "declined")]),
    ("collect the action items of last week's meetings", "done", None,
     [("notes-laptop", "list the open action items", "done"),
      ("notes-desktop", "list the open action items", "done")]),
    ("draw a new logo and put it on the product page", None, None,     # left open
     [("release-desk", "place the picture on the page", "done")]),
]
# (need, the index in GOALS of the case that should be among those shown)
CASE_NEEDS = [
    ("make a report with charts", 0),
    ("the quarterly numbers as a report for our partners", 1),
    ("get the web site's new version live", 2),
    ("translate an interview recording into French", 3),
    ("why did the backup not run last night", 4),
    ("copy all the photos onto another drive", 5),
    ("what is still open from the meetings last week", 6),
    ("turn recorded interviews into translated text", 3),
]
# each shares a word with a goal above, and is like none of them; the last is
# like the goal nobody closed, which is no case
NO_CASE_NEEDS = [
    "charge the drive's battery pack",
    "find a new chair for the desk",
    "translate the error codes of the printer",
    "draw a logo for the product",
]
# a good case and a failed one fit the same need: both are shown
CONTRAST_NEED = ("report with charts", {"done", "failed"})


def build_goals(conn: sqlite3.Connection) -> list[str]:
    """The past goals; returns their uids, in the order of GOALS."""
    from . import registry_goal as rg
    t, uids = 1_800_000_000.0, []
    for n, (goal, result, second, members) in enumerate(GOALS):
        by, at = f"agent {n}", t + n * 100
        g = rg.open_goal(conn, goal, by=by, now=at)
        uids.append(g["uid"])
        for name, part, outcome in members:
            cap.record(conn, name, outcome, part, by=by, goal=g["uid"])
        if result:
            rg.verdict(conn, g["uid"], result, by=by, now=at + 50)
        if second:
            rg.verdict(conn, g["uid"], second, by="another agent", now=at + 60)
    return uids


def run_cases(embedder=None) -> dict:
    """The past-goal half of the eval."""
    from .db import connect
    conn = connect(":memory:")
    build(conn)
    every = [(q, flt) for q, flt, _ in QUESTIONS] + [(q, {}) for q in NOTHING] \
        + [(q, {}) for q, _ in CASE_NEEDS] + [(q, {}) for q in NO_CASE_NEEDS]

    def members():
        return [[(p["name"], p["score"], [m["name"] for m in p.get("group") or []]) for p in
                 cap.find(conn, q, embedder=embedder, **flt)["providers"]] for q, flt in every]
    before = members()
    uids = build_goals(conn)
    moved = [q for (q, _), a, b in zip(every, before, members()) if a != b]

    def shown(q):
        c = cap.find(conn, q, embedder=embedder)["cases"]
        return c["shown"] if c else []
    misses, false_hits = [], []
    for q, want in CASE_NEEDS:
        got = [g["uid"] for g in shown(q)]
        if uids[want] not in got:
            misses.append((q, GOALS[want][0], [GOALS[uids.index(u)][0] for u in got]))
    for q in NO_CASE_NEEDS + NOTHING:
        got = shown(q)
        if got:
            false_hits.append((q, [g["goal"] for g in got]))
    contrast = {g["result"] for g in shown(CONTRAST_NEED[0])} == CONTRAST_NEED[1]
    conn.close()
    found = len(CASE_NEEDS) - len(misses)
    return {"found": found, "asked": len(CASE_NEEDS), "misses": misses,
            "false_hits": false_hits, "moved": moved, "contrast": contrast,
            "passed": found >= (6 if embedder else 5) and not false_hits and not moved
            and contrast,
            "matched_by": "keywords and meaning" if embedder else "keywords"}


def report_cases(r: dict) -> str:
    lines = [f"[{r['matched_by']}] past goals: the right one shown {r['found']}/{r['asked']}; "
             f"false cases {len(r['false_hits'])}; member answers changed {len(r['moved'])}; "
             f"good and failed shown together: {'yes' if r['contrast'] else 'NO'}: "
             f"{'PASS' if r['passed'] else 'FAIL'}"]
    lines += [f"  miss: {q!r} wanted {w!r}, got {g}" for q, w, g in r["misses"]]
    lines += [f"  false case: {q!r} -> {g}" for q, g in r["false_hits"]]
    lines += [f"  MEMBERS CHANGED: {q!r}" for q in r["moved"]]
    return "\n".join(lines)


def build(conn: sqlite3.Connection) -> None:
    for p in PROVIDERS:
        cap.add(conn, by="eval", **p)
    for n in CONFIRMED:
        cap.confirm(conn, n, by="eval")
    for n in RETIRED:
        cap.retire(conn, n, by="eval")
    t = 1_800_000_000.0
    cap.beat(conn, {"computer": "laptop", "folder": "/work/index"}, "session-a", now=t)
    cap.end(conn, "session-a", now=t + 60)
    cap.beat(conn, {"computer": "laptop", "folder": "/work/elsewhere"}, "session-b",
             now=t + 120)


def run(embedder=None) -> dict:
    from .db import connect
    conn = connect(":memory:")
    build(conn)
    right = asked = 0
    misses, leaks, false_hits = [], [], []
    for q, flt, want in QUESTIONS:
        res = cap.find(conn, q, embedder=embedder, **flt)
        got = [p["name"] for p in res["providers"]]
        for p in res["providers"]:
            if not cap._passes(p, cap._clean_filters(flt)):
                leaks.append((q, p["name"]))
            if p["name"] in RETIRED:
                leaks.append((q, p["name"]))
        if want is None:
            if got:
                false_hits.append((q, got))
            continue
        asked += 1
        if got and got[0] == want:
            right += 1
        else:
            misses.append((q, want, got))
    for q in NOTHING:
        got = [p["name"] for p in cap.find(conn, q, embedder=embedder)["providers"]]
        if got:
            false_hits.append((q, got))
    shape = []
    res = cap.find(conn, TWIN_QUESTION, embedder=embedder)
    lead = res["providers"][0] if res["providers"] else None
    if not lead or lead["super"] != "note-taker" or len(lead["group"]) != 1 \
            or sum(p["super"] == "note-taker" for p in res["providers"]) != 1:
        shape.append("twins not grouped as one answer")
    text = "\n".join(cap.answer_lines(cap.find(conn, DOWN_QUESTION, embedder=embedder)))
    if "not running since" not in text or "can be started" not in text \
            or "start: open a terminal" not in text:
        shape.append("the down member's state or start line is missing")
    from . import registry_run as rr
    owner = rr.owner_lines(rr.View(conn, "laptop", 1_800_000_000.0 + 300))
    if not any(x.startswith("backup-runner on laptop should always run") for x in owner) \
            or "`registry start NAME`" not in cap.map_lines(conn, "laptop")[-1]:
        shape.append("the always member that is down is not on the owner's list, or the "
                     "map does not say how to ask for a start")
    if not cap.unlisted(conn) or "session-b" in str(
            cap.find(conn, "work elsewhere session", embedder=embedder)):
        shape.append("the unlisted session is missing or was returned")
    conn.close()
    return {"right_first": right, "asked": asked, "rate": right / asked if asked else 0.0,
            "misses": misses, "leaks": leaks, "false_hits": false_hits, "shape": shape,
            "passed": (asked and right / asked >= 0.8) and not leaks and not false_hits
            and not shape,
            "matched_by": "keywords and meaning" if embedder else "keywords"}


def report(r: dict) -> str:
    lines = [f"[{r['matched_by']}] right first {r['right_first']}/{r['asked']} "
             f"({r['rate']:.0%}); filter leaks {len(r['leaks'])}; "
             f"false answers {len(r['false_hits'])}: {'PASS' if r['passed'] else 'FAIL'}"]
    lines += [f"  miss: {q!r} wanted {w}, got {g}" for q, w, g in r["misses"]]
    lines += [f"  LEAK: {q!r} -> {n}" for q, n in r["leaks"]]
    lines += [f"  false answer: {q!r} -> {g}" for q, g in r["false_hits"]]
    lines += [f"  SHAPE: {x}" for x in r["shape"]]
    return "\n".join(lines)


def main() -> int:
    from .core import MemoryStore
    st = MemoryStore(db_path=":memory:")
    emb = st._auto_resolve_embedder()
    out = [report(run(None)), report_cases(run_cases(None))]
    if emb is not None:
        out += [report(run(emb)), report_cases(run_cases(emb))]
    print("\n".join(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
