"""Goals: which members were used together for what, and how it went
(capability registry, loop 3).

Someone who puts several members to work on one thing opens a goal, and closes
it with a verdict. What each member did is a part of it. The next agent with a
goal like it can see what was tried, by whom, and how it was judged: a lookup
shows past cases beside the members it found, and they change nothing in which
members those are or in what order.

FornixDB keeps the account and judges nothing. It never picks members for a
goal, never ranks by results, never starts or contacts anyone. Each line is
its writer's own word, and is shown as that.

A goal is open, left open (nobody touched it for a day: worked out, never
stored), or closed. Its arranger's first verdict closes it. Verdicts are added
and never replaced, so a second opinion stands beside the first.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import re
import sqlite3
import time
import uuid

from . import capability as cap
from .core import _content_terms, _fts_query

RESULTS = ("done", "partly", "failed", "wrong", "dropped")
TOOK_PART = "took-part"       # it was used; nobody said how its part went
VERDICTS_MAX = 6              # others' verdicts on one goal, and of those:
VERDICTS_EACH = 2             # by one writer
VERDICTS_OWN = 3              # the arranger's, and the owner's: never crowded out
LEFT_OPEN = 86400             # an open goal nobody touched this long
HANDLE = 5                    # hex digits of the uid a person types
CASES_READ = 300              # a lookup reads the newest this many closed goals
CASES_SHOWN = 2
WORDS_SHARED = 2              # words a need and a past goal must share (see `like`)
# what a lookup shows of one case, so two of them stay short
SHORT_PARTS, SHORT_VERDICTS, SHORT_TEXT = 4, 3, 80
# Below this cosine a past goal matched by meaning alone is no match. Higher than
# for members (0.33): from the past-goal half of capability_eval, 2026-12, a need
# like no goal reached 0.39 and the real ones started at 0.48. Eight goals is a
# small sample: measure again when there are real ones.
CASE_MEANING_FLOOR = 0.45

_HANDLE_RE = re.compile(r"g[0-9a-f]{5,32}")


def handle(uid: str) -> str:
    return "g" + uid[:HANDLE]


def is_handle(word: str) -> bool:
    return bool(_HANDLE_RE.fullmatch(str(word or "").lower()))


def _uid(v) -> str:
    if not re.fullmatch(r"[0-9a-f]{32}", str(v or "")):
        raise cap.RegistryError("a goal's uid is 32 hex digits")
    return str(v)


# ------------------------------------------------------------------- wording

# True while a tool call (MCP) is being answered: its caller cannot type a
# command, so every hint names the tool's own fields.
_MCP: contextvars.ContextVar = contextvars.ContextVar("goal_words_for_mcp", default=False)


@contextlib.contextmanager
def for_mcp():
    token = _MCP.set(True)
    try:
        yield
    finally:
        _MCP.reset(token)


def _say(cli: str, mcp: str) -> str:
    return mcp if _MCP.get() else cli


# ------------------------------------------------------------------ reading

def _as_goal(r) -> dict:
    g = dict(r)
    g["verdicts"] = json.loads(g["verdicts"] or "[]")
    return g


def _has(conn) -> bool:
    return cap._has_table(conn, "reg_goal")


def get(conn, uid: str) -> dict | None:
    r = conn.execute("SELECT * FROM reg_goal WHERE uid = ?", (uid,)).fetchone() \
        if _has(conn) else None
    return _as_goal(r) if r else None


def find_handle(conn, word: str) -> dict:
    """The goal a typed handle names; more digits tell two apart."""
    w = str(word).lower()
    rows = conn.execute("SELECT * FROM reg_goal WHERE substr(uid, 1, ?) = ?",
                        (len(w) - 1, w[1:])).fetchall() if _has(conn) and is_handle(w) else []
    if not rows:
        raise cap.RegistryError(f"no goal {word} (" + _say(
            "`registry goal`", 'update_provider action "goal" alone') + " lists the latest)")
    if len(rows) > 1:
        raise cap.RegistryError(f"{word} fits {len(rows)} goals: give more digits: "
                                + ", ".join("g" + r["uid"][:12] for r in rows))
    return _as_goal(rows[0])


def _names_one(conn, word: str) -> bool:
    try:
        return bool(find_handle(conn, word))
    except cap.RegistryError:
        return False


def _is(g: dict, by: str, by_uid: str | None, here: str | None) -> bool:
    """Is this caller the goal's arranger? By member when it is one, else by
    the writer's name, matched as a use is."""
    from .registry_run import same_writer
    if by_uid or g.get("by_uid"):
        return bool(by_uid) and g.get("by_uid") == by_uid
    return same_writer(g["by"], by, here)


def state(g: dict, now: float | None = None) -> str:
    """open, left open or closed."""
    if g.get("closed"):
        return "closed"
    return "left open" if (now or time.time()) - g["touched"] > LEFT_OPEN else "open"


def mine(conn, *, by: str, by_uid: str | None = None, here: str | None = None) -> dict | None:
    """The caller's goal that is not closed, left open or not. One at most."""
    if not _has(conn):
        return None
    for r in conn.execute("SELECT * FROM reg_goal WHERE closed IS NULL ORDER BY began DESC"):
        g = _as_goal(r)
        if _is(g, by, by_uid, here):
            return g
    return None


def takes(conn, uid: str | None, *, by: str | None, by_uid: str | None = None,
          here: str | None = None) -> str | None:
    """The goal's uid when this writer may file a part under it: only its
    arranger may. Asked on every copy, so nobody writes into another's case.
    A closed one still takes the arranger's late word on a member it used."""
    g = get(conn, uid) if uid else None
    return g["uid"] if g and _is(g, by or "", by_uid, here) else None


def touch(conn, uid: str | None, at: float) -> None:
    """Work was done under it. One left open stays left open: only a verdict of
    its arranger ends that. Inside the caller's write."""
    if uid:
        conn.execute("UPDATE reg_goal SET touched = MAX(touched, ?) WHERE uid = ? "
                     "AND closed IS NULL AND touched >= ?", (at, uid, at - LEFT_OPEN))


def current(conn, *, by: str, by_uid: str | None = None, here: str | None = None,
            now: float | None = None) -> dict | None:
    """The goal new parts belong to: the caller's, while it is open. One left
    open takes none, or work of another day would be filed under it."""
    g = mine(conn, by=by, by_uid=by_uid, here=here)
    return g if g and state(g, now) == "open" else None


def parts(conn, uid: str) -> list[dict]:
    """What each member did, in order. `took-part` gives way to a real
    outcome for the same member that came later."""
    rows = [dict(r) for r in conn.execute(
        "SELECT p.name, p.uid, p.status, p.held_by, p.model_version AS model_now, r.at, r.by, r.request, "
        "r.outcome, r.note, r.model_version FROM reg_record r JOIN reg_provider p "
        "ON p.id = r.provider_id WHERE r.goal = ? ORDER BY r.at, r.id", (uid,))]
    said = {r["uid"] for r in rows if r["outcome"] != TOOK_PART}
    out = []
    for r in rows:
        if r["outcome"] == TOOK_PART and r["uid"] in said:
            continue
        r["earlier_model"] = (r["model_version"] or None) != (r["model_now"] or None)
        out.append(r)
    return out


def using(conn, uid: str) -> list[dict]:
    """Members in use under this goal now: their parts are not known yet."""
    return [dict(r) for r in conn.execute(
        "SELECT p.name, u.why, u.began, u.by, u.by_uid FROM reg_use u JOIN reg_provider p "
        "ON p.uid = u.uid WHERE u.goal = ? AND u.ended IS NULL ORDER BY u.began, u.id", (uid,))]


def result(g: dict) -> str | None:
    """How a closed goal counts: the owner's latest word if there is one,
    else what everyone agrees on, else "disputed". None while it is open."""
    if not g.get("closed"):
        return None
    vs = g["verdicts"]
    owner = [v for v in vs if v.get("owner")]
    if owner:
        return owner[-1]["result"]
    last = {}                       # a writer's later verdict is its word now
    for v in vs:                    # (its name gains its computer at a fetch: the mark doesn't)
        last["" if v.get("arranger") else v["by"]] = v["result"]
    return next(iter(last.values())) if len(set(last.values())) == 1 else "disputed"


def only_its_own_word(g: dict) -> bool:
    """Judged by nobody but its arranger."""
    return all(v.get("arranger") for v in g["verdicts"])


# -------------------------------------------------------------- past cases

def _case_texts(conn, goals: list[dict]) -> list[str]:
    """What a past goal is found by: its line, and what its parts were asked."""
    asked: dict[str, list[str]] = {}
    for uid, req in conn.execute("SELECT goal, request FROM reg_record "
                                 "WHERE goal IS NOT NULL ORDER BY at, id"):
        if req and req != cap.NOT_SAID:
            asked.setdefault(uid, []).append(req)
    return [". ".join([g["goal"], *asked.get(g["uid"], [])]) for g in goals]


def _by_words(need: str, texts: list[str]) -> dict[int, float]:
    """{index: score} of the texts that share enough words with the need. The
    index is made in memory for this one lookup, so nothing has to be rebuilt
    when a mirror is replaced."""
    terms = _content_terms(need)
    if not terms or not texts:
        return {}
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE VIRTUAL TABLE t USING fts5(text, tokenize = 'porter unicode61')")
        db.executemany("INSERT INTO t(rowid, text) VALUES (?, ?)", enumerate(texts))
        # "report" and "reports" are one word: count stems, as the index does
        db.execute("CREATE VIRTUAL TABLE q USING fts5(text, tokenize = 'porter unicode61')")
        db.executemany("INSERT INTO q(rowid, text) VALUES (?, ?)", enumerate(terms))
        db.execute("CREATE VIRTUAL TABLE qv USING fts5vocab(q, 'instance')")
        stems = {stem: terms[i] for stem, i in db.execute("SELECT term, doc FROM qv")}
        terms = list(stems.values())
        shared: dict[int, int] = {}
        for w in terms:
            for (i,) in db.execute("SELECT rowid FROM t WHERE t MATCH ?", (_fts_query(w),)):
                shared[i] = shared.get(i, 0) + 1
        enough = min(WORDS_SHARED, len(terms))
        hits = {i: -b for i, b in db.execute(
            "SELECT rowid, bm25(t) FROM t WHERE t MATCH ?",
            (_fts_query(" ".join(terms), "OR"),)) if shared.get(i, 0) >= enough}
        # bm25 is near zero or below it when most of a few rows hold the word:
        # how many words are shared leads, bm25 tells equals apart
        top = max((abs(b) for b in hits.values()), default=0) or 1.0
        return {i: 0.5 + 0.4 * shared[i] / len(terms) + 0.1 * max(b, 0.0) / top
                for i, b in hits.items()}
    finally:
        db.close()


def like(conn, need: str, *, embedder=None) -> dict | None:
    """Closed goals like this need: {count, results, own_word, shown}, or None.

    Matched on words and meaning as members are, with one difference: a member
    counts on one shared word, a past goal needs WORDS_SHARED. There are a few
    members and their entries are written to be found; goals pile up, and one
    common word ("report", "check") would put an unrelated case under nearly
    every lookup.

    The best match is shown, and the best one with a different result when
    there is one, so a failure never hides behind a success. Results play no
    other part: they are counted, never a rate, and nothing is left out for
    having gone badly."""
    if not _has(conn):
        return None
    goals = [_as_goal(r) for r in conn.execute(
        "SELECT * FROM reg_goal WHERE closed IS NOT NULL ORDER BY closed DESC LIMIT ?",
        (CASES_READ,))]
    if not goals:
        return None
    texts = _case_texts(conn, goals)
    scores = _by_words(need, texts)
    if embedder is not None:
        try:
            from .vectors import cosine
            vecs = embedder.embed([need, *texts])
            for i, v in enumerate(vecs[1:]):
                c = cosine(vecs[0], v)
                if i in scores:
                    scores[i] = scores[i] * 0.5 + max(c, 0.0)
                elif c >= CASE_MEANING_FLOOR:
                    scores[i] = c
        except Exception:
            pass                        # an optional layer never breaks a lookup
    if not scores:
        return None
    ranked = [goals[i] for i in sorted(scores, key=lambda i: (-scores[i], i))]
    shown = ranked[:1]
    shown += [g for g in ranked[1:] if result(g) != result(shown[0])][:CASES_SHOWN - 1]
    results: dict[str, int] = {}
    for g in ranked:
        results[result(g)] = results.get(result(g), 0) + 1
    return {"count": len(ranked), "results": results,
            "own_word": sum(only_its_own_word(g) for g in ranked),
            "shown": [{**g, "result": result(g), "parts": parts(conn, g["uid"]),
                       "lines": case_lines(conn, g, short=True)} for g in shown]}


def like_lines(cases: dict | None, *, limits: bool = False) -> list[str]:
    """The block under a lookup; nothing at all when no past goal matches.
    `limits`: the lookup had exact filters, which are about members."""
    if not cases:
        return []
    said = [f"{cases['results'][r]} {r}" for r in (*RESULTS, "disputed") if cases["results"].get(r)]
    own = cases["own_word"]
    L = [f"Goals like this before: {cases['count']} ({', '.join(said)}"
         + (f"; {own} judged only by {'its' if own == 1 else 'their'} arranger" if own else "")
         + ")"]
    L += ["  " + x for c in cases["shown"] for x in c["lines"]]
    L.append(f"  {ACCOUNT} A few cases are examples, not proof."
             + (" The limits you asked for were not applied to them." if limits else ""))
    return L


# ------------------------------------------------------------------ writes

_ANY_RESULT = ", ".join(RESULTS[:-1]) + " or " + RESULTS[-1]


def _ways_to_close(g: dict) -> str:
    return _say("`registry goal " + "|".join(RESULTS) + " \"what happened\"` closes it",
                f'update_provider action "goal", outcome {_ANY_RESULT}, note "what happened" '
                "closes it")


def _insert(conn, uid, goal, by, by_uid, hosted, now) -> None:
    conn.execute("INSERT INTO reg_goal(uid, goal, by, by_uid, hosted, began, touched) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (uid, goal, by, by_uid, int(hosted), now, now))
    cap._event(conn, None, f"goal {handle(uid)}: {goal}", by)


def open_goal(conn, goal: str, *, by: str, by_uid: str | None = None, uid: str | None = None,
              hosted: bool = False, here: str | None = None, now: float | None = None) -> dict:
    """"I am arranging members for this." One open goal per arranger."""
    cap.ensure(conn)
    g = cap._one("goal", goal)
    if not g:
        raise cap.RegistryError("say the goal in one line: " + _say(
            "`registry goal open \"what you want done\"`", 'request "what you want done"'))
    uid = _uid(uid) if uid else uuid.uuid4().hex
    with cap._writing(conn):
        now = now or time.time()
        if get(conn, uid):                              # sent twice
            return get(conn, uid)
        old = mine(conn, by=by, by_uid=by_uid, here=here)
        if old:
            raise cap.RegistryError(f"you have a goal {state(old, now)}, {handle(old['uid'])}: "
                                    f"\"{old['goal']}\". One at a time: {_ways_to_close(old)}")
        _insert(conn, uid, g, by, by_uid, hosted, now)
    return get(conn, uid)


def _room(g: dict, stamp: str, arranger: bool, owner: bool) -> None:
    """Few verdicts are kept, and nobody can use up the arranger's or the
    owner's: a goal nobody may close would block its arranger for good."""
    vs = g["verdicts"]
    if owner or arranger:
        n = sum(bool(v.get("owner") if owner else v.get("arranger") and not v.get("owner"))
                for v in vs)
        full = n >= VERDICTS_OWN
    else:
        others = [v for v in vs if not (v.get("owner") or v.get("arranger"))]
        full = len(others) >= VERDICTS_MAX \
            or sum(v["by"] == stamp for v in others) >= VERDICTS_EACH
    if full:
        raise cap.RegistryError(f"{handle(g['uid'])} has as many verdicts as it keeps from "
                                "you or from everyone: yours was not added")


def _verdict(conn, g: dict, res: str, note, check, by, by_uid, owner, hosted, here, now,
             stamp=None) -> None:
    """`stamp`: the name the verdict carries, when it is not the plain `by` that
    says whether this is the arranger."""
    arranger, stamp = _is(g, by, by_uid, here), stamp or by
    closes = arranger and not g["closed"]               # nothing said before stops it
    v = {"result": res, "by": stamp, "at": now, "note": note, "check": check}
    same = [x for x in g["verdicts"] if x["by"] == stamp][-1:]
    if not closes:
        if same and all(same[0].get(k) == v[k] for k in ("result", "note", "check")):
            return                                      # sent twice
        _room(g, stamp, arranger, owner)
    v.update({k: True for k, on in (("owner", owner), ("hosted", hosted),
                                    ("arranger", arranger)) if on})
    if closes:
        _took_part(conn, g, by, now)
    touch(conn, g["uid"], now)
    conn.execute("UPDATE reg_goal SET verdicts = ?, closed = COALESCE(closed, ?) WHERE uid = ?",
                 (json.dumps(g["verdicts"] + [v]), now if closes else None, g["uid"]))
    cap._event(conn, None, f"goal {handle(g['uid'])}: {res}", stamp)


def _took_part(conn, g: dict, by, now: float) -> None:
    """At close: a member used under the goal, with no word on how it went."""
    for r in conn.execute(
            "SELECT p.id, p.model_version, (SELECT w.why FROM reg_use w WHERE w.uid = p.uid "
            "AND w.goal = ? AND w.why IS NOT NULL ORDER BY w.renewed DESC, w.id DESC LIMIT 1) "
            "FROM reg_provider p WHERE p.uid IN (SELECT uid FROM reg_use WHERE goal = ?) "
            "AND NOT EXISTS (SELECT 1 FROM reg_record r WHERE r.provider_id = p.id "
            "AND r.goal = ?)", (g["uid"],) * 3).fetchall():
        cap._add_record(conn, r[0], TOOK_PART, r[2] or cap.NOT_SAID, by=by, now=now,
                        model_version=r[1], goal=g["uid"])


def _result(v) -> str:
    r = cap._choice("result", v, RESULTS)
    if not r:
        raise cap.RegistryError("a result is needed: " + ", ".join(RESULTS))
    return r


def verdict(conn, uid: str, res: str, *, by: str, by_uid: str | None = None,
            note: str | None = None, check: str | None = None, owner: bool = False,
            hosted: bool = False, here: str | None = None, now: float | None = None,
            stamp: str | None = None) -> dict:
    """How the goal went, by whoever says so. The arranger's first one closes
    it; anyone's later one stands beside those before it."""
    res, note, check = _result(res), cap._one("note", note), cap._one("check", check)
    with cap._writing(conn):
        g = get(conn, _uid(uid))
        if not g:
            raise cap.RegistryError(f"no goal {handle(uid)}")
        _verdict(conn, g, res, note, check, by, by_uid, owner, hosted, here,
                 now or time.time(), stamp)
    return get(conn, uid)


def with_parts(items) -> list[tuple[str, str | None]]:
    """`NAME` or `NAME=its part`, as (name, part)."""
    out = []
    for i in items or []:
        name, _, part = str(i).partition("=")
        if not name.strip():
            raise cap.RegistryError(_say("--with", "with") + " takes NAME or NAME=\"its part\"")
        out.append((name.strip(), part.strip() or None))
    return out


def closed_goal(conn, goal: str, res: str, members, *, by: str, by_uid: str | None = None,
                note: str | None = None, check: str | None = None, uid: str | None = None,
                hosted: bool = False, here: str | None = None,
                now: float | None = None) -> dict:
    """After the fact, in one step: the goal, who had a part, and how it went.
    A name nobody has refuses the whole of it."""
    cap.ensure(conn)
    goal, res = cap._one("goal", goal), _result(res)
    note, check = cap._one("note", note), cap._one("check", check)
    if not goal:
        raise cap.RegistryError("say the goal in one line")
    who = []
    for n, part in members:
        pid = cap._pid(conn, n)
        if pid is None:
            raise cap.RegistryError(f"no provider named '{cap.clean_name(n)}' (" + _say(
                "`registry list` shows them)", "find_provider with no need shows them)"))
        who.append((pid, cap._one("part", part)))
    if not who:
        raise cap.RegistryError("say who had a part: " + _say(
            "--with NAME=\"its part\" (repeatable)", 'with ["NAME=its part", ...]'))
    if len({pid for pid, _ in who}) < len(who):
        raise cap.RegistryError("one member is named twice: give each one part")
    uid = _uid(uid) if uid else uuid.uuid4().hex
    with cap._writing(conn):
        now = now or time.time()
        if get(conn, uid):
            return get(conn, uid)
        _insert(conn, uid, goal, by, by_uid, hosted, now)
        for pid, part in who:
            mv = conn.execute("SELECT model_version FROM reg_provider WHERE id = ?",
                              (pid,)).fetchone()[0]
            cap._add_record(conn, pid, TOOK_PART, part or cap.NOT_SAID, by=by, now=now,
                            model_version=mv, goal=uid)
        _verdict(conn, get(conn, uid), res, note, check, by, by_uid, False, hosted, here, now)
    return get(conn, uid)


# ------------------------------------------------------------------ lines

def _span(seconds: float) -> str:
    h = seconds / 3600
    return f"{int(h // 24)} days later" if h >= 48 else "a day later" if h >= 24 else ""


def _clip(text, short: bool) -> str:
    return cap._line(text, SHORT_TEXT) if short else text


def _says(v: dict, closed: float | None, short: bool = False) -> str:
    who = "the owner" if v.get("owner") else cap._who(v["by"])
    late = _span(v["at"] - closed) if closed else ""
    return (f"{v['result']}, says {who}" + (" (a hosted login)" if v.get("hosted") else "")
            + (f" {late}" if late else "")
            + (f" (checked: {_clip(v['check'], short)})" if v.get("check") else "")
            + (f": {_clip(v['note'], short)}" if v.get("note") else ""))


def _part_text(p: dict, short: bool = False) -> str:
    tags = (" [retired]" if p["status"] == "retired" else
            " [not admitted]" if p["status"] != "confirmed" else
            " [stopped on purpose]" if p.get("held_by") else "") \
        + (" [earlier model]" if p["earlier_model"] else "")
    how = "" if p["outcome"] == TOOK_PART else p["outcome"]
    what = "" if p["request"] == cap.NOT_SAID else _clip(p["request"], short)
    if how and p.get("note"):
        how += f", {_clip(p['note'], short)}"
    inside = ": ".join(x for x in (what, how) if x)
    return p["name"] + tags + (f" ({inside})" if inside else "")


def _main_verdicts(vs: list[dict]) -> list[dict]:
    """The few a short case shows: the owner's latest, the arranger's latest,
    then the latest of the others, in the order they were given."""
    def last(k):
        return [i for i, v in enumerate(vs) if v.get(k)][-1:]
    order = last("owner") + last("arranger") + list(range(len(vs) - 1, -1, -1))
    return [vs[i] for i in sorted(list(dict.fromkeys(order))[:SHORT_VERDICTS])]


def case_lines(conn, g: dict, now: float | None = None, *, short: bool = False) -> list[str]:
    """One goal as every screen shows it: the only place its lines are made.
    `short`: beside a lookup; what it leaves out it says, with where to read it."""
    now = now or time.time()
    st = state(g, now)
    L = [f"{handle(g['uid'])} {time.strftime('%Y-%m-%d', time.localtime(g['began']))} "
         f"\"{g['goal']}\", arranged by {cap._who(g['by'])}"
         + (" (a hosted login)" if g.get("hosted") else "")
         + ("" if st == "closed" else f"; {st}")]
    ps = [_part_text(p, short) for p in parts(conn, g["uid"])]
    if st != "closed":
        ps += [f"{u['name']} (in use" + (f": {u['why']}" if u["why"] else "") + ")"
               for u in using(conn, g["uid"])]
    vs = _main_verdicts(g["verdicts"]) if short else g["verdicts"]
    left = [f"{n} more {what}" for n, what in (
        (len(ps) - SHORT_PARTS if short else 0, "with a part"),
        (len(g["verdicts"]) - len(vs), "with a verdict")) if n > 0]
    if short:
        ps = ps[:SHORT_PARTS]
    L.append("  with " + ", ".join(ps) if ps else "  no member has a part in it yet"
             if st != "closed" else "  no member's part was recorded")
    if vs:
        L.append("  " + "; ".join(_says(v, g["closed"], short) for v in vs))
    if left:
        h = handle(g["uid"])
        L.append(f"  and {', '.join(left)} ("
                 + _say(f"`registry goal {h}`", f'find_provider name "{h}"') + ")")
    return L


def latest(conn, limit: int = 10) -> list[dict]:
    if not _has(conn):
        return []
    return [_as_goal(r) for r in conn.execute(
        "SELECT * FROM reg_goal ORDER BY began DESC LIMIT ?", (limit,))]


def goal_lines(conn, own: dict | None, now: float | None = None) -> list[str]:
    """`registry goal` alone: the caller's goal, then the latest of anyone."""
    L = []
    if own:
        L += ["your goal:"] + ["  " + x for x in case_lines(conn, own, now)] \
            + [f"  {_ways_to_close(own)}"]
    rest = [g for g in latest(conn) if not own or g["uid"] != own["uid"]]
    if rest:
        L.append("latest goals:")
        L += ["  " + x for g in rest for x in case_lines(conn, g, now)]
        L.append(ACCOUNT)
    return L or ["no goals yet. " + _say(
        "`registry goal open \"what you want done\"`",
        'update_provider action "goal", request "what you want done"')
        + " opens one before you put several members to work on it"]


ACCOUNT = "Each line is its writer's account; FornixDB checked none of it."


def opened_lines(g: dict) -> list[str]:
    kept = f"goal kept ({handle(g['uid'])}); you are arranging it."
    if _MCP.get():
        return [kept,
                '  add a member: update_provider action "record", name, outcome, request '
                '"its part" (once it is done)',
                f'  close it: {_ways_to_close(g).removesuffix(" closes it")}, '
                'check "how you know"']
    return [kept + " This wrote a record; it searched nothing.",
            "  add a member: `registry start NAME \"its part\"`, or once it is done "
            "`registry record NAME --outcome done \"its part\"`",
            "  close it: `registry goal " + "|".join(RESULTS) + " \"what happened\" --check "
            "\"how you know\"`"]


def change_for(conn, own: dict | None, *, text: str | None = None, res: str | None = None,
               which: str | None = None, members=None, note: str | None = None,
               check: str | None = None, opening: bool = False) -> dict:
    """The one change a `goal` request asks for, from the command line or MCP:
    open one, close the caller's own, a verdict on `which`, or (with members)
    one already finished. `opening`: `goal open` was said, so `text` is the
    goal whatever it begins with."""
    text, res = (text or "").strip() or None, (res or "").strip().lower() or None
    if members and (which or not res):
        raise cap.RegistryError(_say("--with", "with")
                                + " records a finished goal: say how it went and the goal, "
                                + _say("`registry goal done \"GOAL\" --with NAME=\"its part\"`",
                                       'outcome done, request "GOAL"'))
    first = (text or "").split(" ")[0]
    if not (which or res or opening) and is_handle(first) and _names_one(conn, first):
        which, text = first, None           # a verdict with its result left out
    if which:
        if not res:
            raise cap.RegistryError("say how it went: " + ", ".join(RESULTS))
        return {"op": "verdict", "uid": find_handle(conn, which)["uid"], "result": res,
                "note": note or text, "check": check}
    if members:
        return {"op": "goal", "goal": text, "result": res, "note": note, "check": check,
                "with": with_parts(members)}
    if not res:
        if check or note:
            raise cap.RegistryError(f"a note and {_say('--check', 'check')} go with how the goal went, once it is "
                                    "known: opening one takes only the goal")
        return {"op": "goal", "goal": text}
    if not own:
        raise cap.RegistryError("you have no open goal. To record one after the fact: " + _say(
            f"`registry goal {res} \"GOAL\" --with NAME=\"its part\" --check \"how you know\"`",
            f'outcome {res}, request "GOAL", with ["NAME=its part"], check "how you know"'))
    return {"op": "verdict", "uid": own["uid"], "result": res, "note": note or text,
            "check": check}


def answer(conn, g: dict, *, by: str, by_uid: str | None, here: str | None,
           embedder=None) -> list[str]:
    """What the caller is told once its change is in the copy: for a goal just
    opened, past ones like it too."""
    if g["verdicts"]:
        return said_lines(conn, g, by=by, by_uid=by_uid, here=here)
    return opened_lines(g) + like_lines(like(conn, g["goal"], embedder=embedder))


def said_lines(conn, g: dict, *, by: str, by_uid: str | None, here: str | None) -> list[str]:
    """After a verdict: the goal as everyone sees it now, and what the caller
    still holds. A close releases nothing."""
    L = case_lines(conn, g)
    other = current(conn, by=by, by_uid=by_uid, here=here)
    if other and other["uid"] != g["uid"]:
        L.append(f"your goal {handle(other['uid'])} \"{cap._line(other['goal'], NOTE_GOAL)}\" is "
                 f"still open: {_ways_to_close(other)}")
    held = [u["name"] for u in using(conn, g["uid"]) if _is(u, by, by_uid, here)]
    if held:
        L.append("you still use " + ", ".join(held) + ": " + _say(
            "`registry release NAME --outcome ...`",
            'update_provider action "release", name, outcome'))
    return L


NOTE_AGAIN = 24 * 3600          # the note without a goal: once a session in this long
NOTE_GOAL = 60                  # characters of an open goal its note repeats


def note_for(conn, member: dict, cmd: str, said: dict, *, by: str, by_uid: str | None = None,
             here: str | None = None, now: float | None = None) -> str | None:
    """What a host says to an agent that has just messaged an admitted member:
    how to keep a record of it, once. None when there is nothing to say. `said`
    is what this session was told before, changed in place: {"a": when,
    "b": {goal uid: [member uids]}}. `cmd` runs FornixDB on this host. It
    records nothing: a message is not yet a part in anything."""
    now, name = now or time.time(), member["name"]
    g = current(conn, by=by, by_uid=by_uid, here=here, now=now)
    if g is None:
        if now - (said.get("a") or 0) < NOTE_AGAIN:
            return None
        said["a"] = now
        return (f"[FornixDB note: nothing was recorded, and this is not a search result.] {name} "
                "is a member of this system's registry. If you asked it to do part of a job for "
                "you, then before your final answer write down how it went, in one command: "
                f"`{cmd} registry goal done \"THE JOB IN ONE LINE\" --with {name}=\"what it did\" "
                "--check \"how you know\"` (partly or failed in place of done if so; one --with "
                "for each member you used). It only writes a record for the next agent. For a "
                "reply or a passing question, do nothing.")
    told = said.setdefault("b", {}).setdefault(g["uid"], [])
    if member["uid"] in told or any(p["uid"] == member["uid"] for p in parts(conn, g["uid"])) \
            or any(u["name"] == name for u in using(conn, g["uid"])):
        return None
    told.append(member["uid"])
    return (f"[FornixDB note: nothing was recorded.] {name} has no part yet in your open goal "
            f"{handle(g['uid'])} \"{cap._line(g['goal'], NOTE_GOAL)}\". If this message is part of "
            f"that goal, then once {name} has answered: `{cmd} registry record {name} --outcome "
            "done \"what it did\"` (partly, declined or failed in place of done if so). "
            "Otherwise do nothing.")


def filed_line(g: dict | None) -> str:
    return f"part of your goal {handle(g['uid'])}" if g else ""


def working_lines(conn, now: float | None = None, most: int = 5) -> list[str]:
    """The map's block: goals open now. None left open, and none at all most
    of the time."""
    now = now or time.time()
    gs = [_as_goal(r) for r in conn.execute(
        "SELECT * FROM reg_goal WHERE closed IS NULL AND touched >= ? ORDER BY began DESC",
        (now - LEFT_OPEN,))] if _has(conn) else []
    if not gs:
        return []
    L = ["Goals being worked on:"]
    for g in gs[:most]:
        names = list(dict.fromkeys([p["name"] for p in parts(conn, g["uid"])]
                                   + [u["name"] for u in using(conn, g["uid"])]))
        L.append(f"  {cap._who(g['by'])}: \"{g['goal']}\""
                 + (" with " + ", ".join(names) if names else "")
                 + f" (since {cap._when(g['began'], now)})")
    if len(gs) > most:
        L.append(f"  and {len(gs) - most} more ("
                 + _say("`registry goal`", 'update_provider action "goal"') + ")")
    return L


def of_record(conn, uid: str | None) -> str | None:
    """What a member's record line says of the goal it was a part of."""
    g = get(conn, uid) if uid else None
    return f"for \"{g['goal']}\" ({result(g) or 'not closed'})" if g else None
