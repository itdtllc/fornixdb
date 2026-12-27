"""Consolidation — the "sleep step" (Design §13).

P3a ships the mechanical, judgment-free part: decay is live in ranking
(core.effective_salience) and this module reports when a consolidation pass is
DUE. P3c adds `propose()`: a mechanical worklist of the four judgment-requiring
moves (session distillation, gist repair, near-duplicate merges, contradiction
candidates) which a thinking AI reviews and applies via existing primitives
(store/supersede/link/tag/set-gist) — FornixDB never rewrites memories on its
own (§6.5). propose() is read-only and model-free: pair similarity comes from
vectors already in the embedding table, so it runs on AI-less endpoints too
(the lists are simply emptier there).

Cadence (owner-approved 2026-06-11): due after 7 days or 10 new sessions since
the last pass; per-store overrides in meta (consolidate_days / consolidate_sessions).
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from . import clock
from .core import (GIST_MAX_CHARS as WRITE_PATH_GIST_MAX, HELPFUL_USE_WEIGHT,
                   REFERENCED_USE_WEIGHT, MemoryStore, _content_terms, now_iso,
                   split_gist)
from .db import SESSION_SCOPED_META_PREFIXES
from .multistore import get_config, set_config
from .vectors import cosine, from_blob

DEFAULT_DAYS = 7
DEFAULT_SESSIONS = 10

# §13.3 thresholds (provisional, same spirit as core's ranking constants)
GIST_MAX_CHARS = WRITE_PATH_GIST_MAX   # longer gists are summaries that failed
GIST_NONALPHA_FRAC = 0.30     # hash/jargon density that hurts embeddings + scanning
MERGE_COSINE = 0.88           # near-duplicate: propose a merge
CONTRA_COSINE = 0.70          # same-topic band: AI checks for contradiction
ASSOC_COSINE = 0.60           # related-but-distinct: a NEW connection to weave
NEAR_DUP_COSINE = 0.85        # write-time "you may have just re-stored #N" nudge —
                              # below MERGE so abbreviation-level restatements
                              # ("1000 req/min" vs "1000 requests per minute" ≈ 0.88)
                              # still nudge; corrections (~0.96) and unrelated
                              # (<0.5) stay clearly on either side
MAX_PAIR_PROPOSALS = 15       # per list, best first — a pass is incremental
CHRONIC_MIN_PUSHES = 6        # pushes with zero downstream use before a row is
                              # a DISPOSITION question; the per-memory floor
                              # penalty already quiets it from 3 (core.
                              # FLOOR_MIN_IMPRESSIONS) and saturates by ~7, so
                              # by 6 the mechanical remedy has fully applied
                              # and the row is still being pushed

# Lifecycle-aware heal (Fix A, 2026-06-16): a memory recording an OPEN task
# ("(5) performance — investigate the lag") stays live and recallable even after
# a LATER memory records its closure ("tasks 5+6 shipped"), because closure is
# usually logged as a NEW sibling rather than a supersede. Similarity alone can't
# fix this: "X is a task" and "X is done" are OPPOSITE in status yet near-identical
# in vocabulary, so embeddings group them as merge/relates, never supersede WITH
# DIRECTION. The missing signal is LIFECYCLE LANGUAGE — an older memory phrased as
# a task, resolved by a newer one phrased as closure. Similarity then only confirms
# the two are about the same subject; the language carries the direction.
RESOLUTION_COSINE = 0.50      # "same subject" gate; the language gates carry precision
_CLOSURE_RE = re.compile(
    r"\b(shipped|done|resolved|closed|completed?|finished|fixed|implemented|"
    r"merged|landed)\b|\bcommit\s+[0-9a-f]{7,}", re.I)
_TASK_RE = re.compile(
    r"\b(tasks?|to-?dos?|backlog|remaining|next steps?|to build|to add|"
    r"should build|needs? to|planned|plan to|open items?|wip|in progress|"
    r"pending|investigate)\b", re.I)
# "NOT fixed yet", "isn't done", "never finished": a closure word under a
# negation says the opposite. Up to two words may sit between ("not yet fixed").
_NEGATED_RE = re.compile(r"\b(not|no|never|isn't|aren't|wasn't|hasn't|haven't|"
                         r"didn't|won't|yet to)\W+(?:\w+\W+){0,2}$", re.I)


# A status word in a NAME goes stale: the name stays with every edition while
# the content moves on (field note 2026-12-14: "... (IN PROGRESS)" kept as the
# title of the DONE edition).
_OPEN_STATUS_RE = re.compile(r"\b(in[ -]progress|wip|to-?do|pending|draft|ongoing|"
                             r"underway|not (?:yet )?(?:done|started|finished))\b", re.I)


def stale_status(name: str | None, text: str | None) -> str | None:
    """The open-status words in `name` when this edition's text reads as
    closed, e.g. "IN PROGRESS"; else None."""
    if not name or not text:
        return None
    m = _OPEN_STATUS_RE.search(name)
    lede = text.strip().split("\n", 1)[0][:200]
    return m.group(0) if m and _closes(lede) else None


def stale_status_note(name: str | None, text: str | None) -> str | None:
    word = stale_status(name, text)
    if not word:
        return None
    return (f"the name still says \"{word}\" but this edition reads as finished. "
            f"A name stays with every edition, so a status in it goes stale; "
            f"keep the status in the text, and leave it out of names for new notes.")


def _closes(text: str | None) -> bool:
    """True when `text` carries closure language that is not negated."""
    for m in _CLOSURE_RE.finditer(text or ""):
        if not _NEGATED_RE.search(text[max(0, m.start() - 40):m.start()]):
            return True
    return False

# Subject-overlap corroboration for WEAK pairs (2026-08-01). In a store whose
# rows all come from a handful of long-running projects, cosine just above
# RESOLUTION_COSINE means little more than "same project vocabulary": measured
# live, every false proposal in a 13-pair batch sat at 0.51–0.54, where a
# promiscuous status memory ("v0.8.15 published…", "P3 DONE…") reads as the
# closure of any older row that happens to contain a task word. Those pairs
# shared at most 3 subject words; genuinely-related pairs shared 6–18.
#
# So: below RESOLUTION_STRONG_COSINE the pair must also SAY the same nouns.
# Above it the embedding is evidence enough on its own — which is what keeps a
# terse real closure ("dark mode shipped" over "to add: dark mode") working,
# since such a pair scores high precisely because it is short and on-subject.
RESOLUTION_STRONG_COSINE = 0.65
RESOLUTION_MIN_SUBJECT_OVERLAP = 4
# Lifecycle vocabulary is excluded from the overlap count: two memories both
# saying "shipped" share a status word, not a subject.
_SUBJECT_STOPWORDS = frozenset("""
the a an and or of to in on for with is are was were be been it its this that
at by from as we i you they not no do does did have has had will would can
could should new old more most all any each other than then so if but out up
down over under again once here there when where why how now see session live
task tasks done shipped resolved closed complete completed finished fixed
implemented merged landed backlog remaining pending planned wip progress
""".split())
_SUBJECT_WORD_RE = re.compile(r"[a-z][a-z0-9_.-]{2,}")


def _subject_words(text: str) -> set:
    """Content words a memory's headline actually names — the nouns a real
    task/closure pair has in common, minus lifecycle status vocabulary."""
    return {w for w in _SUBJECT_WORD_RE.findall((text or "").lower())
            if w not in _SUBJECT_STOPWORDS}


def _subject_corroborated(cosine_value: float, head_older: str,
                          head_newer: str) -> bool:
    """A weak-cosine lifecycle pair must ALSO share subject words (see above)."""
    if cosine_value >= RESOLUTION_STRONG_COSINE:
        return True
    shared = _subject_words(head_older) & _subject_words(head_newer)
    return len(shared) >= RESOLUTION_MIN_SUBJECT_OVERLAP


def _headline(gist: str | None, detail: str | None, lede_chars: int = 160) -> str:
    """The text the lifecycle gates should read: a memory's GIST plus the first
    line of its detail — its announced subject — NOT the whole body.

    Why this matters (the precision the 0.50 cosine cannot give): a long
    status/resume memory incidentally contains the project's entire vocabulary —
    task words AND closure words alike. Matching _TASK_RE / _CLOSURE_RE over its
    full text then misfires: a design note that merely MENTIONS "shipped" once,
    deep in a table, reads as a closure and gets proposed as resolving some
    unrelated task it happens to share nouns with. A genuine task or closure note
    states its status in its headline (the gist is the human-written title; for a
    short single-purpose memory the gist *is* the whole memory). Scoping the gates
    to the headline keeps the real lifecycle pairs and drops the incidental ones."""
    g = (gist or "").strip()
    lede = (detail or "").strip().split("\n", 1)[0][:lede_chars]
    return f"{g}\n{lede}"


# Auto-captured session records: the host writes one per Claude Code session,
# and its headline is the USER'S OPENING REQUEST quoted verbatim — not a status
# the memory itself asserts.
_TRANSCRIPT_SOURCE = "claude-code-transcript"


def _lifecycle_pair_ok(older_kind, older_source, newer_kind, newer_source) -> bool:
    """May this (older -> newer) pair be proposed as task -> closure?

    The lifecycle gates read language, and language lies about two row shapes.
    Both were found live (store #721, 2026-07-29) and both are guarded here so
    the dream pass and the write-time nudge cannot disagree:

    1. A FEEDBACK row is a STANDING RULE, not a task. An owner directive has no
       completion state — it holds until the owner revokes it, and only another
       directive can revoke it. This is the destructive case rather than a merely
       noisy one: accepting the suggestion tombstones a rule out of the corpus in
       a single command. Live case: "do NOT write Python procedural geometry
       generators" tripped _TASK_RE on "to add" inside the owner's QUOTED words,
       and an unrelated session pickup saying "implemented" was offered as its
       closure. So a feedback row may only be closed by another feedback row —
       which still allows the real case of a directive restated or broadened.

    2. An AUTO-CAPTURED SESSION row asserts nothing. "tell me the next steps"
       reads as an open task forever, and "we just completed the paths" reads as
       a closure of it, so every pick-up-the-project session appears to close
       every other one. Barred from BOTH sides: neither a task nor a closure."""
    if _TRANSCRIPT_SOURCE in ((older_source or ""), (newer_source or "")):
        return False
    if (older_kind or "") == "feedback" and (newer_kind or "") != "feedback":
        return False
    return True


_UNSET = object()


def _distinct_pairs(store: MemoryStore) -> set:
    """Pairs the reviewer has accepted as legitimately distinct — a 'distinct'
    link in either direction. Unordered (frozenset) so callers never care which
    side the accept was written from.

    A 'refines' link settles a pair too: one note adds to or corrects a part of
    the other, so both stay live, and replacing either would hide what is still
    true. That holds as well for the links a Markdown import makes from a
    subsection to its parent."""
    return {frozenset((r["memory_id"], r["related_id"])) for r in store.conn.execute(
        "SELECT memory_id, related_id FROM memory_link "
        "WHERE relation IN ('distinct', 'refines')")}


# Fewer new memories than this: a pass has nothing to do, so nobody is told it is due.
DUE_MIN_NEW = 5


def status(store: MemoryStore) -> dict:
    last = get_config(store, "last_consolidated")
    days_cfg = int(get_config(store, "consolidate_days", str(DEFAULT_DAYS)))
    sessions_cfg = int(get_config(store, "consolidate_sessions", str(DEFAULT_SESSIONS)))

    if last:
        days_since = (clock.now() - datetime.fromisoformat(last)).days
        new_sessions = store.conn.execute(
            "SELECT count(*) c FROM session WHERE started > ?", (last,)
        ).fetchone()["c"]
        new_memories = store.conn.execute(
            "SELECT count(*) c FROM memory WHERE recorded_time > ?", (last,)
        ).fetchone()["c"]
    else:
        days_since, new_sessions = None, store.conn.execute(
            "SELECT count(*) c FROM session").fetchone()["c"]
        new_memories = store.conn.execute(
            "SELECT count(*) c FROM memory").fetchone()["c"]

    due = last is None or days_since >= days_cfg or new_sessions >= sessions_cfg
    reason = ("never consolidated" if last is None else
              f"{days_since}d since last (threshold {days_cfg}d)" if days_since >= days_cfg else
              f"{new_sessions} new sessions (threshold {sessions_cfg})" if new_sessions >= sessions_cfg
              else "not due")
    return {
        "last_consolidated": last,
        "days_since": days_since,
        "new_sessions": new_sessions,
        "new_memories": new_memories,
        "due": due,
        "reason": reason,
    }


def mark_done(store: MemoryStore) -> str:
    """Record that a consolidation pass completed (called by the AI that ran
    it — P3c — or manually after a hand-run pass)."""
    ts = now_iso()
    set_config(store, "last_consolidated", ts)
    return ts


# ---------------------------------------------------------- the AI worklist

# A number a person reads as a number: a date, a size, a percentage, a version,
# a range, a "#12" or "L5". Short digit groups joined by the usual separators,
# with at most a short prefix and unit. "5df803f" and "a1b2" do not match.
_READABLE_NUMBER = re.compile(
    r"[^\w\s]*[A-Za-z]{0,2}\d{1,8}(?:[^\w\s]+\d{1,8})*[A-Za-z%]{0,3}[^\w\s]*")


def _is_noise(token: str) -> bool:
    """Hash, code or jargon: at most half letters (hex ids sit near 50%), and
    neither a readable number nor a lone symbol such as "+" or "->"."""
    if sum(c.isalpha() for c in token) > len(token) / 2:
        return False
    if not any(c.isalnum() for c in token):
        return False
    return not _READABLE_NUMBER.fullmatch(token)


def _gist_problem(gist: str, detail: str | None) -> str | None:
    if len(gist) > GIST_MAX_CHARS:
        return f"{len(gist)} chars (max {GIST_MAX_CHARS})"
    tokens = gist.split()
    if tokens:
        noise = sum(1 for t in tokens if _is_noise(t))
        if noise / len(tokens) > GIST_NONALPHA_FRAC:
            return f"{noise}/{len(tokens)} tokens are codes, not words"
        if not any(sum(c.isalpha() for c in t) > len(t) / 2 for t in tokens):
            return "no words, only numbers or symbols"
    # A gist that is a raw truncation of a MUCH longer detail wants a real
    # summary. But gist==detail (or detail only a little longer) is a normal
    # one-line memory — and remember() stores gist=content[:120], so flagging
    # every short/truncated memory is noise. Only flag a genuine summary gap.
    if detail and len(detail) > 2 * len(gist) and detail.startswith(gist):
        return "gist is a raw truncation of much longer detail"
    return None


def gist_backfill(store: MemoryStore, apply: bool = False,
                  limit: int | None = None, embedder=None) -> dict:
    """Split over-long LIVE gists the way the write path now splits new ones,
    folding the overflow into detail.

    The actionable half of the dream's "gists to tidy" complaint. Dream reports
    that a gist is too long; rewriting it into a better SUMMARY needs judgement
    and stays a worklist for the owner, but moving the overflow to where
    drill-down already reads it needs none — `split_gist` is lossless and
    idempotent, so this changes no meaning, only which column the words sit in.

    That is why it is a plain UPDATE and not a supersede. Superseding is for new
    knowledge that contradicts old; using it here would tombstone hundreds of
    rows and break their lineage chains to record nothing new. This is the same
    kind of mechanical, reversible reshaping the retention tiers do.

    Two things must follow the edit or recall silently degrades: the FTS index
    (handled by the memory_au trigger, which fires on gist/detail) and the
    vectors — chunk 0 is `name + gist`, so an unsplit 3600-char gist embeds as
    ONE blurred vector. Re-embedding after the split is most of the win here.

    Dry run unless `apply` — propose-not-dispose."""
    rows = store.conn.execute(
        "SELECT id, gist, detail, retention_tier FROM memory "
        "WHERE superseded_time IS NULL AND length(gist) > ? "
        "ORDER BY length(gist) DESC", (WRITE_PATH_GIST_MAX,)).fetchall()
    proposals = []
    from .tiers import load_detail
    for r in rows:
        old_detail, tiered = r["detail"], False
        if old_detail is None and r["retention_tier"] != "hot":
            old_detail, tiered = load_detail(store, dict(r)), True
            if old_detail is None:
                continue      # its detail is out of reach: the overflow would hide it
        gist, detail = split_gist(r["gist"] or "", old_detail)
        if gist == (r["gist"] or ""):      # nothing the split can improve
            continue
        proposals.append({"id": r["id"], "old_chars": len(r["gist"] or ""),
                          "new_chars": len(gist), "gist": gist, "detail": detail,
                          "had_detail": bool(old_detail), "tiered": tiered})
        if limit and len(proposals) >= limit:
            break
    out = {"candidates": proposals, "applied": 0, "reembedded": 0,
           "ceiling": WRITE_PATH_GIST_MAX}
    if not apply or not proposals:
        return out
    store._check_writable()
    with store.write_txn() as conn:
        for p in proposals:
            conn.execute("UPDATE memory SET gist = ?, detail = ? WHERE id = ?",
                         (p["gist"], p["detail"], p["id"]))
            if p["tiered"]:       # the whole detail is in the row again
                conn.execute("UPDATE memory SET retention_tier = 'hot' WHERE id = ?",
                             (p["id"],))
                conn.execute("DELETE FROM detail_archive WHERE memory_id = ?", (p["id"],))
    out["applied"] = len(proposals)
    # After the commit, mirroring store(): an embedding failure must never undo
    # a write that already landed. A row left with its old vector is stale, not
    # lost — `embed` backfill is the safety net.
    emb = store._resolve_embedder(embedder)
    if emb is not None:
        from .vectors import embed_memory
        for p in proposals:
            try:
                embed_memory(store, emb, p["id"])
                out["reembedded"] += 1
            except Exception:
                pass
    return out


META_GC_KEEP_DAYS = 30    # a session's bookkeeping is worth keeping while the
                          # work is still recent enough to be looked at again


def meta_gc(store: MemoryStore, keep_days: int = META_GC_KEEP_DAYS,
            apply: bool = False) -> dict:
    """Collect per-session meta keys whose session ended long ago.

    Every session writes one set of these — which memories it was pushed, where
    its cadence stood, which project it pinned — and nothing ever removed them,
    so they accumulate for the life of the store. They are bookkeeping, not
    memories and not configuration: collecting them loses no knowledge, which is
    why this is judgement-free housekeeping rather than a worklist.

    SAFETY: a key is collectable only when the store HAS a session row for it.
    Session rows are written when a session ENDS, so a key with no row belongs
    to a session that is still running — collecting those would re-push memories
    that session has already seen and re-show its writeback hint. Orphans are
    counted and reported, never deleted.

    Dry run unless `apply`."""
    cutoff = (clock.now() - timedelta(days=keep_days)).replace(
        microsecond=0).isoformat()
    collectable: list[str] = []
    for prefix in SESSION_SCOPED_META_PREFIXES:
        collectable += [r[0] for r in store.conn.execute(
            """SELECT m.key FROM meta m JOIN session s ON m.key = ? || s.id
               WHERE COALESCE(s.ended, s.started) < ?""", (prefix, cutoff))]
    scoped = sum(
        store.conn.execute(
            "SELECT COUNT(*) FROM meta WHERE key LIKE ? || '%'", (prefix,)
        ).fetchone()[0] for prefix in SESSION_SCOPED_META_PREFIXES)
    out = {"collectable": collectable, "session_scoped": scoped,
           "live_or_unrecorded": scoped - len(collectable),
           "cutoff": cutoff, "deleted": 0}
    if not apply or not collectable:
        return out
    store._check_writable()
    with store.write_txn() as conn:
        conn.executemany("DELETE FROM meta WHERE key = ?",
                         [(k,) for k in collectable])
    out["deleted"] = len(collectable)
    return out


TOPICLESS_MIN_PROJECT_ROWS = 5   # below this a project has no vocabulary to
                                 # suggest from, and every word looks distinctive
MAX_TOPIC_SUGGESTIONS = 3


# Words that survive the RETRIEVAL stopword filter (core._STOPWORDS) but still
# cannot name what a memory is ABOUT. The two lists do different jobs and must
# not be merged: core's list protects ranking, where "day" in both a query and a
# row is weak but real evidence, so removing it there would change scores. Here
# the question is different — "day" as a TOPIC connects every memory that
# mentions a day to every other, which is an edge that carries no meaning and
# dilutes the ones that do.
#
# The test each word has to fail: could a person answer "what is this memory
# about?" with it? Time words, counts, generic verbs of doing, bare qualifiers
# and generic actors all fail. Domain words stay out of this list even when they
# look bland — "recall", "release", "server" name real subjects in some store.
_TOPIC_STOPWORDS = frozenset("""
now never always today tomorrow yesterday day days time times week weeks month
months year years hour hours minute minutes date dates ago later earlier soon
next last first second third final morning night evening afternoon while before
after during until since yet already sometimes often once twice recent recently
one two three four five six seven eight nine ten hundred thousand per half lot
lots number numbers count counts less least lower higher plus minus
work works working worked done thing things stuff way ways part parts case cases
point points item items step steps side sides place places end ends start starts
started begin began left right read reads write writes wrote written run runs ran
put puts say says said tell tells told ask asks asked see sees saw seen look
looks looked take takes taken took give gives given gave let lets keep keeps kept
find finds found add adds added set sets try tries tried call calls called show
shows showed shown seem seems turn turns turned move moves moved hold holds held
stop stops stopped help helps helped mean means meant happen happens happened
become becomes became remain remains stay stays leave leaves bring brings
shipped built fix fixed fixes making doing having being
good bad better best worse worst big small large long short high low old real
sure fine okay able likely possible actual actually really probably maybe instead
rather without within because though although however therefore whether unless
upon across against between among through around behind beyond above below near
far else enough quite almost exactly simply nearly entirely fully
user users owner app apps session sessions note notes someone something anything
everything nothing everyone anyone others whatever whichever via etc
""".split())

# An EXISTING topic is worth suggesting only once it is a cluster. A topic
# carried by one or two memories is a coinage, not vocabulary: suggesting it
# spreads a word nobody has committed to, and the whole reason to prefer known
# topics over fresh ones is that they already connect something.
TOPIC_MIN_CLUSTER = 3

# A FRESH word must appear in at least this many of the project's memories. The
# old floor was 2 — a single other memory — which is the thinnest possible
# evidence that a word means anything in this project, and it is where most of
# the junk came from.
TOPIC_MIN_PROJECT_DF = 3


def _is_topic_shaped(word: str) -> bool:
    """False for tokens that are identifier fragments rather than subjects:
    bare numbers, anything starting with a digit ('72b', '4k'), and a single
    letter followed by digits ('e01', 'v2'). A measurement or a version is not
    a subject. Words like 'model2vec' or 'sqlite3' keep their digits and stay
    eligible, because the letters come first and carry the meaning."""
    if not word or word[0].isdigit():
        return False
    return not (len(word) > 1 and word[0].isalpha() and word[1:].isdigit())


def _topic_candidates(store: MemoryStore, rows: list, project) -> dict:
    """Suggest topics for untagged rows from the words their own PROJECT already
    uses — distinctive within it, but not unique to one memory.

    A word that appears in every memory of a project says nothing (it is the
    project); a word that appears in exactly one says nothing either (it cannot
    connect anything). Topics earn their keep in between, which is also the only
    band that can produce an EDGE — and edges are what the field settles on.

    Suggestions only. The dream proposes; a topic is a judgement about what a
    memory is ABOUT, and the store never makes that call itself."""
    # Topic names the store ALREADY uses, with how many memories carry each.
    # These come first, and the reason is the whole point of the exercise: a
    # topic creates an EDGE only when another memory shares it. Reusing the
    # vocabulary already in the store connects this memory to that one; coining
    # a fresh word connects it to nothing and settles nothing.
    existing = {r["name"]: r["n"] for r in store.conn.execute(
        """SELECT t.name, COUNT(*) n FROM topic t
           JOIN memory_topic mt ON mt.topic_id = t.id
           JOIN memory m ON m.id = mt.memory_id AND m.superseded_time IS NULL
           GROUP BY t.name""")}
    corpus = [dict(r) for r in store.conn.execute(
        "SELECT id, gist FROM memory WHERE superseded_time IS NULL "
        "AND COALESCE(project,'') = COALESCE(?,'')", (project,))]
    if len(corpus) < TOPICLESS_MIN_PROJECT_ROWS and not existing:
        return {}
    df = {}
    for r in corpus:
        for w in set(_content_terms(r["gist"] or "")):
            df[w] = df.get(w, 0) + 1
    ceiling = max(len(corpus) // 4, TOPIC_MIN_PROJECT_DF)   # not "the project"
    out = {}
    for r in rows:
        terms = [w for w in _content_terms(r["gist"] or "")
                 if w not in _TOPIC_STOPWORDS and _is_topic_shaped(w)]
        # 1) words this memory uses that are ALREADY an established topic
        #    somewhere in the store — each one is an edge to the memories
        #    carrying it, best-connected first
        known = sorted((w for w in terms
                        if existing.get(w, 0) >= TOPIC_MIN_CLUSTER),
                       key=lambda w: -existing[w])
        # 2) otherwise words distinctive within the project: common enough to
        #    connect several memories, rare enough not to just name the project.
        #    A word that is a topic somewhere but below the cluster floor falls
        #    through to here and has to earn its place on project evidence.
        fresh = [w for w in terms
                 if existing.get(w, 0) < TOPIC_MIN_CLUSTER
                 and TOPIC_MIN_PROJECT_DF <= df.get(w, 0) <= ceiling]
        fresh.sort(key=lambda w: (-df[w], -len(w)))
        picks = known + fresh
        if picks:
            out[r["id"]] = picks[:MAX_TOPIC_SUGGESTIONS]
    return out


def _topicless_scan(store: MemoryStore, exclude_ids: set[int]) -> list:
    """Live memories carrying NO topic, with suggestions drawn from their project.

    Topics are half the glue the field clusters on — the other half is links —
    so an untagged memory can be recalled by its words but can never be found
    BY ASSOCIATION. Measured on this store, topic coverage of new memories fell
    from 89% in one month to 32% in the next, and the projects written during
    that stretch are the ones whose beats stopped settling."""
    rows = [dict(r) for r in store.conn.execute(
        """SELECT id, gist, project FROM memory m
           WHERE superseded_time IS NULL
             AND NOT EXISTS (SELECT 1 FROM memory_topic t WHERE t.memory_id = m.id)
           ORDER BY recorded_time DESC""")]
    rows = [r for r in rows if r["id"] not in exclude_ids]
    if not rows:
        return []
    by_project = {}
    for r in rows:
        by_project.setdefault(r["project"], []).append(r)
    out = []
    for project, group in by_project.items():
        suggestions = _topic_candidates(store, group, project)
        for r in group:
            out.append({"id": r["id"], "project": project,
                        "gist": r["gist"],
                        "suggest": suggestions.get(r["id"], [])})
    # newest first: recent untagged memories are the ones still being recalled
    out.sort(key=lambda d: -d["id"])
    return out


_RELEASE = re.compile(r"\b(?:\d+\.\d+\.\d+|20\d{6}[a-z]?)\b")


def _different_releases(a: str, b: str) -> bool:
    """Both gists name versions or dated builds, and not the same ones: two
    events told in the same words ("upgraded to 1.2.0", "upgraded to 1.3.0"),
    where a merge would lose one of them."""
    ra, rb = set(_RELEASE.findall(a)), set(_RELEASE.findall(b))
    return bool(ra and rb and ra != rb)


_DATED = re.compile(r"\b(?:20\d\d-)?(?:0[1-9]|1[0-2])-[0-3]\d\b")
DATED_HEAD = 110      # a report names its day in its opening words


def _two_reports(gists: list[str]) -> bool:
    """Both gists open with a date: most likely reports of two events, which
    can't outdate each other the way two statements of a fact can."""
    return all(_DATED.search(g[:DATED_HEAD]) for g in gists)


def _pair_scan(store: MemoryStore, exclude_ids: set[int]) -> tuple[list, list, list]:
    """Cosine pairs from STORED vectors (dominant model only), best first:
      merges       — same-kind near-duplicates (>= MERGE_COSINE)
      contras      — same-kind same-topic band (CONTRA..MERGE): check contradiction
      associations — related-but-UNLINKED pairs to connect with a NEW 'relates'
                     link: cross-kind at any qualifying cosine, or same-kind in
                     [ASSOC, CONTRA). This is dreaming's generative half — making
                     connections that didn't exist, not just pruning."""
    model_row = store.conn.execute(
        "SELECT model, count(*) c FROM embedding GROUP BY model "
        "ORDER BY c DESC LIMIT 1").fetchone()
    if model_row is None:
        return [], [], [], {"merges": 0, "contradictions": 0,
                            "associations": 0}
    # Episodic rows are TIMELINE events, not standing knowledge: two similar
    # session/diary summaries ("Chat <date>: reviewed the morning" vs "…last
    # night") are distinct events, not an outdated fact or a duplicate to merge —
    # and they flood the pair lists with templated false neighbors. Consolidation
    # pairs only operate on facts/lessons/refs; the timeline axis handles episodic.
    rows = store.conn.execute(
        """SELECT m.id, m.kind, m.gist, e.vector FROM memory m
           JOIN embedding e ON e.memory_id = m.id AND e.model = ? AND e.chunk = 0
           WHERE m.superseded_time IS NULL AND m.kind != 'episodic'""",
        (model_row["model"],)).fetchall()
    rows = [r for r in rows if r["id"] not in exclude_ids]
    vecs = {r["id"]: from_blob(r["vector"]) for r in rows}
    supersede_linked = {(r["memory_id"], r["related_id"]) for r in store.conn.execute(
        "SELECT memory_id, related_id FROM memory_link WHERE relation='supersedes'")}
    # a reviewed pair accepted as legitimately distinct (the pair-level
    # reality-ok/noise-ok) — never re-proposed as merge or contradiction
    distinct_linked = _distinct_pairs(store)
    # an association must be NEW — skip any pair already connected by any relation
    any_linked = {(r["memory_id"], r["related_id"]) for r in store.conn.execute(
        "SELECT memory_id, related_id FROM memory_link")}

    merges, contras, assocs = [], [], []
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            cos = cosine(vecs[a["id"]], vecs[b["id"]])
            if cos < ASSOC_COSINE:
                continue
            ab, ba = (a["id"], b["id"]), (b["id"], a["id"])
            if a["kind"] == b["kind"] and cos >= CONTRA_COSINE:
                if ab in supersede_linked or ba in supersede_linked:
                    continue
                if frozenset(ab) in distinct_linked:
                    continue
                entry = {"ids": [a["id"], b["id"]], "cosine": round(cos, 3),
                         "kind": a["kind"], "gists": [a["gist"], b["gist"]]}
                same = (cos >= MERGE_COSINE and not _different_releases(
                    a["gist"] or "", b["gist"] or ""))
                (merges if same else contras).append(entry)
            else:  # cross-kind, or same-kind below the contradiction band
                if ab in any_linked or ba in any_linked:
                    continue
                assocs.append({"ids": [a["id"], b["id"]], "cosine": round(cos, 3),
                               "kinds": [a["kind"], b["kind"]],
                               "gists": [a["gist"], b["gist"]]})
    for lst in (merges, contras, assocs):
        lst.sort(key=lambda e: e["cosine"], reverse=True)
    # Pairs of dated reports go last. Read on one live store, they filled all 15
    # places and hid every outdated fact; none of the 95 closest was one.
    contras.sort(key=lambda e: _two_reports(e["gists"]))
    # The cap keeps a pass reviewable; the TOTALS come back with it because a
    # worklist that shows 15 and says nothing about the rest reads as "there
    # are 15". Weaving is the one move here that is purely additive, and on a
    # young project it is worth far more than the cap suggests: measured on
    # this store, weaving the association backlog took the settle rate of a
    # low-glue workload from 19.8% to 50.5% with no query losing an answer.
    totals = {"merges": len(merges), "contradictions": len(contras),
              "associations": len(assocs)}
    return (merges[:MAX_PAIR_PROPOSALS], contras[:MAX_PAIR_PROPOSALS],
            assocs[:MAX_PAIR_PROPOSALS], totals)


# "Supersedes #12", "CORRECTION to #12": a note's own words for what it replaces
_SAYS_REPLACES = re.compile(
    r"\b(?:supersed(?:es|ed|ing)|corrects|correction to|replaces|updates)\s+"
    r"(?:(?:the|store|memory|note)\s+)*#(\d{1,9})\b", re.I)
SAID_MIN_SHARED = 3     # subject words both must hold: a synced note's "#12"
                        # may be another store's number, a different memory here


def _said_text(r) -> str:
    return f"{r['gist'] or ''}\n{r['detail'] or ''}"


def _said_about(new, old) -> bool:
    """Is `old`, the number `new` names, a note on the same matter?"""
    return old["id"] < new["id"] and len(
        set(_content_terms(_said_text(old))) & set(_content_terms(_said_text(new)))
    ) >= SAID_MIN_SHARED


def said_note(store: MemoryStore, new_id: int) -> tuple[str, set[int]]:
    """For the writer, at the moment of storing: the live memories this one says
    it replaces, corrects or updates. Saying it changes nothing in the store.
    Returns (what to tell the writer or "", the ids named)."""
    sql = "SELECT id, gist, detail FROM memory WHERE id = ?"
    new = store.conn.execute(sql, (new_id,)).fetchone()
    decided = {r[0] for r in store.conn.execute(
        "SELECT related_id FROM memory_link WHERE memory_id = ? "
        "AND relation IN ('supersedes', 'distinct', 'refines')", (new_id,))}
    found: dict[int, str] = {}
    for m in _SAYS_REPLACES.finditer(_said_text(new) if new else ""):
        old = store.conn.execute(sql + " AND superseded_time IS NULL",
                                 (int(m.group(1)),)).fetchone()
        if old and old["id"] not in decided and _said_about(new, old):
            found.setdefault(old["id"], m.group(0))
    return "\n".join(
        f'it says "{said}", but #{old} still counts as current: saying it does not '
        f"replace it. If this memory holds everything that is still true, "
        f"`supersede {old} {new_id}`; if it changes only a part, "
        f"`link {new_id} {old} --relation refines`"
        for old, said in found.items()), set(found)


def _said_scan(store: MemoryStore, exclude_ids: set[int]) -> list:
    """A live note that says it replaces, corrects or updates another live one:
    the writer named the pair and forgot the `supersede`. Needs no vectors.
    A `refines` link is the writer's answer that only a part changed."""
    rows = {r["id"]: r for r in store.conn.execute(
        "SELECT id, kind, gist, detail FROM memory WHERE superseded_time IS NULL")
        if r["id"] not in exclude_ids}
    linked = {frozenset((r["memory_id"], r["related_id"])) for r in store.conn.execute(
        "SELECT memory_id, related_id FROM memory_link "
        "WHERE relation IN ('supersedes', 'distinct', 'refines')")}

    out, seen = [], set()
    for new in rows.values():
        for m in _SAYS_REPLACES.finditer(_said_text(new)):
            old = rows.get(int(m.group(1)))
            if old is None:
                continue
            pair = frozenset((old["id"], new["id"]))
            if pair in linked or pair in seen:
                continue
            if not _said_about(new, old):
                continue
            seen.add(pair)
            out.append({"ids": [old["id"], new["id"]], "cosine": None,
                        "said": m.group(0), "kinds": [old["kind"], new["kind"]],
                        "gists": [old["gist"], new["gist"]]})
    out.sort(key=lambda e: e["ids"][1], reverse=True)
    return out[:MAX_PAIR_PROPOSALS]


def pair_evidence(m: dict) -> str:
    """Why a resolution is proposed: the newer note's own words, or closeness."""
    return f'it says "{m["said"]}"' if m.get("said") else f"cos {m['cosine']:.2f}"


def _resolution_scan(store: MemoryStore, exclude_ids: set[int]) -> list:
    """Lifecycle-aware heal (Fix A): an OLDER task memory resolved by a NEWER one
    carrying closure language — propose supersede(old -> new) WITH direction.

    Differs from _pair_scan in two ways that matter: it INCLUDES episodic rows
    (the "shipped/done" note usually lands in a session/diary memory, the kind
    _pair_scan deliberately skips) and it gates on lifecycle LANGUAGE, not
    similarity band. Cosine here only confirms the pair is about the same
    subject (>= RESOLUTION_COSINE); the task/closure regexes give the supersede
    its direction — the one thing a status-flip's near-identical embeddings
    cannot. Propose-only (§6.5): the reviewing AI applies the supersede."""
    model_row = store.conn.execute(
        "SELECT model, count(*) c FROM embedding GROUP BY model "
        "ORDER BY c DESC LIMIT 1").fetchone()
    if model_row is None:
        return []
    rows = store.conn.execute(
        """SELECT m.id, m.kind, m.source, m.gist, m.detail, m.recorded_time, e.vector
           FROM memory m
           JOIN embedding e ON e.memory_id = m.id AND e.model = ? AND e.chunk = 0
           WHERE m.superseded_time IS NULL""",
        (model_row["model"],)).fetchall()
    rows = [r for r in rows if r["id"] not in exclude_ids]
    # cosine runs on the full-text embeddings (above); the lifecycle gates read
    # only the HEADLINE (see _headline) — incidental "shipped"/"backlog" keywords
    # buried in a long status memory must not pass as task/closure direction.
    head = {r["id"]: _headline(r["gist"], r["detail"]) for r in rows}
    # Words first, vectors second. The language gates read one memory at a time
    # and few pass, so only task x closure pairs are ever compared. Comparing
    # every pair and reading the words after took minutes on a store of
    # thousands, for the same answers.
    order = {r["id"]: ((r["recorded_time"] or ""), i)
             for i, r in enumerate(rows)}
    tasks = [r for r in rows if _TASK_RE.search(head[r["id"]])]
    closures = [r for r in rows if _closes(head[r["id"]])]
    vecs = {r["id"]: from_blob(r["vector"]) for r in tasks + closures}
    supersede_linked = {(r["memory_id"], r["related_id"]) for r in store.conn.execute(
        "SELECT memory_id, related_id FROM memory_link WHERE relation='supersedes'")}
    distinct_linked = _distinct_pairs(store)

    out = []
    for older in tasks:
        for newer in closures:
            # the NEWER memory is the resolution; order by recorded_time so the
            # supersede direction is unambiguous (the closure entry wins)
            if order[older["id"]] >= order[newer["id"]]:
                continue
            if not _lifecycle_pair_ok(older["kind"], older["source"],
                                      newer["kind"], newer["source"]):
                continue
            cos = cosine(vecs[older["id"]], vecs[newer["id"]])
            if cos < RESOLUTION_COSINE:
                continue
            if frozenset((older["id"], newer["id"])) in distinct_linked:
                continue
            if not _subject_corroborated(cos, head[older["id"]],
                                         head[newer["id"]]):
                continue
            if (older["id"], newer["id"]) in supersede_linked \
                    or (newer["id"], older["id"]) in supersede_linked:
                continue
            out.append({"ids": [older["id"], newer["id"]], "cosine": round(cos, 3),
                        "kinds": [older["kind"], newer["kind"]],
                        "gists": [older["gist"], newer["gist"]]})
    out.sort(key=lambda e: (-e["cosine"], e["ids"]))    # a tie never changes the list
    return out[:MAX_PAIR_PROPOSALS]


# ------------------------------------------------------------ reality check
# A memory that points at the filesystem can silently rot: the file moves or
# is deleted and the pointer stays live and recallable. (The motivating case,
# 2026-07-01: the project's own design doc vanished in a disk reorg and its
# pointer memories sat stale for two weeks until someone happened to reach for
# it.) Human memory is embedded in perception — you notice the gap the next
# time you look at the shelf. This scan is that primitive sense organ: during
# a dream, verify file-path claims against the world and surface what is
# missing. Propose-not-dispose (§6.5): a missing path may be an unmounted
# volume, a moved file, or a memory worth superseding — judgment stays with
# the reviewing AI/owner. Episodic rows are exempt for the same reason they
# never carry a staleness flag: they are history, not claims about the
# present. Only paths under THIS machine's home are checked, so pointers to
# other machines (the PC, network shares) never false-positive.

_FS_PATH_RE = re.compile(r"(?:~|/Users)/[^\s`'\"()\[\]{}<>*,;|]+")
_PATH_STRIP = ".,;:!?…"          # sentence punctuation that rides a path's tail
MAX_REALITY_PER_MEMORY = 5       # a pathological detail can't flood the list
MAX_PATH_SPACE_WORDS = 3         # how many spaces a single path segment may
                                 # hold before we stop guessing where it ends
# Paths that are missing by NATURE, not by rot — flagging them is noise
# (measured on the live store's first run, 2026-07-01):
_EPHEMERAL_SEGMENTS = ("Library/Developer/CoreSimulator/",  # sim containers
                       "Library/Caches/")                    # caches


def _extract_paths(text: str) -> list[list[str]]:
    """Candidate filesystem paths in prose: `~/...` or `/Users/...`, trailing
    sentence punctuation stripped. Each entry is a CANDIDATE LIST — the match
    plus space-extended variants, because a path with a space in a segment
    (`Test Cases/…`, `v1.4.0 Data/…`) truncates at the space and reads as
    missing when the real thing exists; if ANY candidate exists the pointer
    is fine. Excluded as unjudgeable (every pattern measured on live runs):
    matches truncated by a placeholder (`AppStore/v<X.Y.Z>` → `…/v`), elided
    paths (`/Users/name/.../x`), template prefixes whose last segment ends
    `_`/`-`, and ephemeral OS containers."""
    out = []
    text = text or ""
    for m in _FS_PATH_RE.finditer(text):
        p = m.group().rstrip(_PATH_STRIP)
        nxt = text[m.end():m.end() + 1]
        if nxt in "<*{…":                     # placeholder cut the match short
            continue
        if p.rstrip("/").count("/") < 2:      # bare "~/x" is too generic to judge
            continue
        if "..." in p:                        # prose elision, never a real name
            continue
        if p.rstrip("/").rsplit("/", 1)[-1].endswith(("_", "-")):
            continue
        if any(seg in p for seg in _EPHEMERAL_SEGMENTS):
            continue
        cands = [p]
        if nxt == " ":                        # maybe a space inside a segment
            tail = re.split(r"[`'\"()\[\]{}<>,;|\n]", text[m.end() + 1:], maxsplit=1)[0]
            # Walk WORD BY WORD, not one word: a segment can hold more than one
            # space ('Field Notes Draft.md', 'Server Tools Beta.app'), and
            # stopping at the first one reported a file that exists as missing.
            joined = p
            for word in tail.split(" ")[:MAX_PATH_SPACE_WORDS]:
                word = word.rstrip(_PATH_STRIP)
                if not word:
                    break
                joined = f"{joined} {word}"
                cands.append(joined)          # …/Test Cases/P20/TestPlan.md
                cut = joined.find("/", len(p) + 1)
                if cut != -1:
                    cands.append(joined[:cut])  # …/Test Cases
                    break                     # the spaced segment ended here
        out.append(cands)
    return out


def _reality_scan(store: MemoryStore) -> list:
    """Live non-episodic memories whose gist/detail names a path under this
    machine's home that no longer exists. Rows tagged `reality-ok` are the
    reviewed-and-accepted ones (a historical mention, a documented default,
    a described absence) — skipped so an accepted flag stays accepted."""
    import os
    home = os.path.expanduser("~")
    out = []
    for r in store.conn.execute(
            """SELECT id, gist, detail FROM memory
               WHERE superseded_time IS NULL AND kind != 'episodic'
                 AND id NOT IN (SELECT mt.memory_id FROM memory_topic mt
                                JOIN topic t ON t.id = mt.topic_id
                                WHERE t.name = 'reality-ok')
               ORDER BY id"""):
        missing, seen = [], set()
        for cands in _extract_paths(f"{r['gist'] or ''}\n{r['detail'] or ''}"):
            full = os.path.expanduser(cands[0])
            if not full.startswith(home + os.sep) or full in seen:
                continue
            seen.add(full)
            if not any(os.path.exists(os.path.expanduser(c)) for c in cands):
                missing.append(cands[0])
            if len(missing) >= MAX_REALITY_PER_MEMORY:
                break
        for p in missing:
            out.append({"id": r["id"], "path": p, "gist": r["gist"]})
    return out


# ------------------------------------------------------------ chronic noise
# The push-noise loop has a mechanical half and a judgment half. Mechanical:
# `effective_floor` already quiets a memory pushed repeatedly but never used
# (bounded penalty, reversible, explicit recall unaffected). Judgment: whether
# such a row should keep LIVING — it may be obsolete (forget/supersede it),
# mis-scoped (`reproject` it), or legitimate-but-rarely-relevant (keep it, quiet
# under the penalty). The floor cannot and should not decide that; the dream
# worklist surfaces the question. Propose-not-dispose (§6.5).

def _chronic_scan(store: MemoryStore) -> list:
    """Live memories pushed >= CHRONIC_MIN_PUSHES times with ZERO push-uses —
    `uses` mirrors the floor math (endorsements weigh HELPFUL_USE_WEIGHT,
    referenced pushes REFERENCED_USE_WEIGHT). Lifetime pulls (recall_count) are
    REPORTED but never exempt a row: a frequently-pulled memory whose pushes
    are all ignored is exactly the "keep, but leave it quiet" case the reviewer
    should see and settle. Rows tagged `noise-ok` are the reviewed-and-accepted
    ones (the reality-ok analogue) — skipped so an accepted row stays accepted.

    Empty while every push rung (L3-L5) is off, the shipped default:
    in earlier versions `surfaced_count` also went up when `brief`, `timeline` or
    `lineage` listed a row, and those counts stay in older stores."""
    from .levels import is_on
    if not any(is_on(store, rung) for rung in ("L3", "L4", "L5")):
        return []
    out = []
    for r in store.conn.execute(
            """SELECT id, kind, project, gist, surfaced_count, recall_count,
                      helpful_count, referenced_count
               FROM memory
               WHERE superseded_time IS NULL AND surfaced_count >= ?
                 AND id NOT IN (SELECT mt.memory_id FROM memory_topic mt
                                JOIN topic t ON t.id = mt.topic_id
                                WHERE t.name = 'noise-ok')
               ORDER BY surfaced_count DESC""", (CHRONIC_MIN_PUSHES,)):
        uses = (HELPFUL_USE_WEIGHT * (r["helpful_count"] or 0)
                + REFERENCED_USE_WEIGHT * (r["referenced_count"] or 0))
        if uses > 0:
            continue
        out.append({"id": r["id"], "kind": r["kind"], "project": r["project"],
                    "pushed": r["surfaced_count"], "pulls": r["recall_count"],
                    "gist": r["gist"]})
        if len(out) >= MAX_PAIR_PROPOSALS:
            break
    return out


def use_credit_refresh(store: MemoryStore) -> dict | None:
    """The mechanical half of push-noise housekeeping, run once per dream pass
    (at open, before the worklist): rescan the host's session transcripts
    (usefulness_scan) and materialize each pushed memory's downstream-reference
    count (`record_referenced`) — the same closing-of-the-loop as
    `usefulness-scan --apply`, no judgment involved. Without a periodic refresh
    the floor's penalty side keeps accruing at push time while its credit side
    goes stale, slowly over-penalizing recently-useful memories — and the
    chronic-noise scan above would misfire on exactly those rows.

    The pairing must be EXPLICIT: the refresh runs only when this store's
    `transcripts_path` config is set (or env FORNIXDB_TRANSCRIPTS overrides it;
    `off` skips — the machine-wide/test switch, like FORNIXDB_VECTORS). A
    transcript's `#id`s belong to the store the host's hooks inject from, and
    ids collide across stores — crediting any OTHER store on the machine writes
    phantom counts onto whatever rows share those numbers (measured live on the
    second store's rows, 2026-07-03, first cross-store dream). No config, no
    scan: a local-model consumer dreams exactly as before. Wire the one store
    the host injects from with e.g.
    `fornixdb config transcripts_path ~/.claude/projects`.
    `dream_use_credit off` hard-disables regardless. Returns None whenever
    skipped, including a configured path that doesn't exist."""
    if store._setting_off("dream_use_credit"):
        return None
    import os
    src = (os.environ.get("FORNIXDB_TRANSCRIPTS")
           or get_config(store, "transcripts_path") or "")
    if not src or src.strip().lower() in ("off", "none", "no", "false", "0"):
        return None
    src = os.path.expanduser(src)
    if not os.path.exists(src):
        return None
    from .usefulness_scan import (outcomes_from_scan,
                                  referenced_counts_from_scan, scan)
    result = scan(src)
    counts = referenced_counts_from_scan(result)
    credited = store.record_referenced(counts)
    # by_channel + outcomes ride along for the dial report: the scan is the one
    # honest push-outcome source (outcomes_from_store's recall proxy is inflated
    # on lived-in stores), and it was just computed — never recomputed for dials
    return {"source": src, "sessions": result["sessions"],
            "memories_scanned": len(counts), "credited": credited,
            "by_channel": result.get("by_channel") or {},
            "outcomes": outcomes_from_scan(result)}


def suppress_refresh(store: MemoryStore) -> dict | None:
    """The judgment-free push-SUPPRESSION refresh, run once per dream pass right
    after the use-credit refresh (they read the same transcript scan): mute the
    memories chronically pushed but never referenced, and un-suppress any that have
    since earned a reference. Same closing-of-the-loop as `suppress --scan --apply`.

    Gated EXACTLY like use_credit_refresh — the id-collision hazard is identical: a
    transcript's `#id`s belong to the one store the host injects from, so the scan
    runs only against this store's `transcripts_path` (env FORNIXDB_TRANSCRIPTS
    overrides; `off` skips). A local-model consumer with no configured path never
    suppresses from a foreign transcript. Skipped (returns None) when the feature is
    off (`proactive_suppression off`), the dream hook is off (`dream_suppress off`),
    or there is no existing transcripts path. Never raises: a scan failure must not
    kill the dream."""
    if store._setting_off("dream_suppress") or store._setting_off("proactive_suppression"):
        return None
    import os
    src = (os.environ.get("FORNIXDB_TRANSCRIPTS")
           or get_config(store, "transcripts_path") or "")
    if not src or src.strip().lower() in ("off", "none", "no", "false", "0"):
        return None
    src = os.path.expanduser(src)
    if not os.path.exists(src):
        return None
    try:
        from .suppress import scan_and_apply
        return scan_and_apply(store, src, apply=True)
    except Exception:
        return None


def _markdown_stale_scan(store: MemoryStore) -> list:
    """The markdown↔store staleness correlation (markdown_stale.scan), gated
    like the other dream hooks: `dream_markdown_stale off` disables, and the
    scan needs the bridge's `native_dir` — no configured markdown directory,
    no scan (a local-model consumer dreams exactly as before). Never raises:
    a malformed markdown file must not kill the dream."""
    if store._setting_off("dream_markdown_stale"):
        return []
    try:
        from .adapters.native_memory import native_dir
        d = native_dir(store)
        if not d:
            return []
        from .markdown_stale import scan
        return scan(store, d)
    except Exception:
        return []


def _secrets_scan(store: MemoryStore) -> list:
    """Rows that look like they hold a credential (secrets_scan.scan), so the
    owner decides what moves to a password manager — most of all before a store
    goes online. `dream_secrets off` disables. Never raises."""
    if store._setting_off("dream_secrets"):
        return []
    try:
        from .secrets_scan import scan
        return scan(store.conn)
    except Exception:
        return []


def _reproject_scan(store: MemoryStore) -> list:
    """Mis-scoped rows are the OTHER root of cross-project push noise (the floor
    penalty and project-scoped pulse only treat symptoms of a wrong/missing
    label). Fold reproject's confident proposals into the worklist: unscoped
    (or --suspect-labeled) rows whose CONTENT points at a project. Best margin
    first. The reviewer applies via `fornixdb reproject --apply` (undo-able) or
    relabels the rows it accepts. Never raises: a dream must not die because a
    model failed to load — reproject falls back to keyword mode on its own, and
    anything harder is reported as an empty list."""
    try:
        from .reproject import propose as reproject_propose
        res = reproject_propose(store)
    except Exception:
        return []
    props = sorted(res["proposals"], key=lambda p: -p["margin"])
    return [{"id": p["id"], "current": p["current"], "proposed": p["proposed"],
             "margin": p["margin"], "gist": p["gist"]}
            for p in props[:MAX_PAIR_PROPOSALS]]


# --------------------------------------------------------------- dial report
# Sleep as self-review of the DIALS: the telemetry the store accrues (floor
# log, field log, the pass-open scan's per-channel rates) exists to answer
# config questions, but nothing was reading it back at decision moments. The
# dream is that moment. Propose-not-dispose applied to configuration itself:
# each entry names the dial, the evidence, and a suggestion — nothing is ever
# flipped here; the owner/AI weighs each line. Every rule has an evidence
# minimum so a thin log can't produce a confident-sounding lie.

DIAL_MIN_SHADOW = 10          # settled beats carrying an unemitted minority
                              # report before dissent-on is worth weighing
DIAL_MIN_IMPRESSIONS = 20     # scanned push impressions before a channel's
                              # reference rate counts as gate evidence


def dial_report(store: MemoryStore, scan_channels: dict | None = None,
                scan_outcomes: dict | None = None) -> list:
    """Evidence-backed config proposals from the accrued telemetry. Read-only.
    `scan_channels` / `scan_outcomes` are the pass-open usefulness scan's
    by-channel rates and per-memory outcomes (use_credit_refresh) — the honest
    push-outcome source; the floor and gate rules stay silent without them
    rather than fall back to the inflated lifetime-recall proxy. Empty list
    when the logs are off or too thin to say anything honest."""
    out = []

    # parallel_dissent: does the tension line have real content? (field log)
    try:
        from .field import field_log_path_for
        from .field_stats import load_beats
        from .field_stats import summarize as summarize_beats
        fs = summarize_beats(load_beats(field_log_path_for(store)))
    except Exception:
        fs = None
    if fs and fs["settled"]:
        dissent_off = store._setting_off("parallel_dissent", default="off")
        if (dissent_off and fs["dissent_shadow"] >= DIAL_MIN_SHADOW
                and fs["dissent_emitted"] == 0):
            out.append({
                "dial": "parallel_dissent", "current": "off",
                "evidence": (f"a minority report existed on {fs['dissent_shadow']} "
                             f"of {fs['settled']} settled beats and was never "
                             "shown (shadow only)"),
                "suggestion": "weigh `config parallel_dissent on` — the tension "
                              "line has real content"})

    # parallel_recall (the L5 gate; default-on 0.5.0–1.6.x, off since 1.7.0): settled-push
    # reference rate vs L4's — after the flip this readout is the REVERT signal
    if scan_channels:
        l4, l5 = scan_channels.get("L4"), scan_channels.get("L5")
        from .levels import dial_default
        recall_on = not store._setting_off(
            "parallel_recall", default=dial_default("parallel_recall"))
        if (l4 and l5 and l4["impressions"] >= DIAL_MIN_IMPRESSIONS
                and l5["impressions"] >= DIAL_MIN_IMPRESSIONS):
            r4 = l4["referenced"] / l4["impressions"]
            r5 = l5["referenced"] / l5["impressions"]
            ev = (f"L5 settled pushes referenced at {r5:.0%} "
                  f"({l5['referenced']}/{l5['impressions']}) vs L4 {r4:.0%} "
                  f"({l4['referenced']}/{l4['impressions']})")
            out.append({
                "dial": "parallel_recall",
                "current": "on" if recall_on else "off (default)",
                "evidence": ev,
                "suggestion": ("settling beats the L4 baseline — evidence FOR "
                               "keeping L5 on" if r5 > r4 else
                               "settling does not beat L4 so far — weigh "
                               "`config parallel_recall off` or revisit the "
                               "settle thresholds")})
        elif recall_on:
            n = l5["impressions"] if l5 else 0
            out.append({
                "dial": "parallel_recall", "current": "on",
                "evidence": (f"only {n} settled-block impressions in the scanned "
                             f"window (need {DIAL_MIN_IMPRESSIONS}+ alongside L4)"),
                "suggestion": "gate still accruing — no readout yet"})

    # push floor: is there a lossless floor? (floor log × honest scan outcomes)
    if scan_outcomes:
        try:
            from .floor_stats import PUSH_CHANNELS, load_records, recommend_floor
            from .floor_stats import _cos as floor_cos
            from .proactive import floor_log_path_for
            # push channels only: L1 pull rows sit on a different floor
            records = load_records(floor_log_path_for(store), channels=PUSH_CHANNELS)
        except Exception:
            records = []
        surfaced = [r for r in records if r.get("decision") == "surfaced"]
        useful = [c for r in surfaced if scan_outcomes.get(r.get("id")) == "useful"
                  and (c := floor_cos(r)) is not None]
        noise = [c for r in surfaced if scan_outcomes.get(r.get("id")) == "noise"
                 and (c := floor_cos(r)) is not None]
        if surfaced:
            rec = recommend_floor(useful, noise)
            if rec.get("verdict") in ("raise_safe", "clean_separation"):
                out.append({
                    "dial": "push floor", "current": "adaptive per-memory",
                    "evidence": (f"scan-labeled surfaced cosines separate: "
                                 f"useful n={len(useful)}, noise n={len(noise)} "
                                 f"(verdict: {rec['verdict']})"),
                    "suggestion": (f"a floor at {rec['suggested_floor']} drops the "
                                   "measured noise with no measured useful loss")})
    return out


def propose(store: MemoryStore) -> dict:
    """Emit the §13.3 worklist. Read-only: nothing is tagged, rewritten, or
    embedded here — the reviewing AI applies what survives its judgment."""
    now = clock.now()
    _, floors = store._decay_cfg()

    distill = []
    for r in store.conn.execute(
            """SELECT m.* FROM memory m
               WHERE m.kind = 'episodic' AND m.source = 'claude-code-transcript'
                 AND m.superseded_time IS NULL
                 AND m.id NOT IN (SELECT mt.memory_id FROM memory_topic mt
                                  JOIN topic t ON t.id = mt.topic_id
                                  WHERE t.name = 'distilled')"""):
        row = dict(r)
        eff = store.effective_salience(row, now)
        if eff > floors.get("episodic", 0.05):  # fully-decayed sessions can wait
            distill.append({"id": row["id"], "eff_salience": round(eff, 3),
                            "gist": row["gist"], "transcript": row["source_ref"]})
    distill.sort(key=lambda d: d["eff_salience"], reverse=True)
    pending_distill = {d["id"] for d in distill}

    gists = []
    for r in store.conn.execute(
            "SELECT id, gist, detail FROM memory WHERE superseded_time IS NULL"):
        if r["id"] in pending_distill:  # distillation rewrites these anyway
            continue
        problem = _gist_problem(r["gist"] or "", r["detail"])
        if problem:
            gists.append({"id": r["id"], "problem": problem, "gist": r["gist"]})

    # undistilled session gists are templated ("Session <date> (N user turns…")
    # and would flood the pair lists with false neighbors — scan without them
    merges, contradictions, associations, pair_totals = _pair_scan(
        store, pending_distill)
    said = _said_scan(store, pending_distill)
    said_pairs = {frozenset(r["ids"]) for r in said}
    resolutions = said + [r for r in _resolution_scan(store, pending_distill)
                          if frozenset(r["ids"]) not in said_pairs]

    # a same-kind task/closure pair can surface in both scans; resolutions carry
    # direction, so they win — drop those pairs from the fuzzier lists
    res_pairs = {frozenset(r["ids"]) for r in resolutions}
    merges = [m for m in merges if frozenset(m["ids"]) not in res_pairs]
    contradictions = [c for c in contradictions if frozenset(c["ids"]) not in res_pairs]

    return {"distill": distill, "gists": gists, "merges": merges,
            "topicless": _topicless_scan(store, pending_distill),
            "pair_totals": pair_totals,
            "contradictions": contradictions, "associations": associations,
            "resolutions": resolutions, "reality": _reality_scan(store),
            "chronic": _chronic_scan(store),
            "reproject": _reproject_scan(store),
            "markdown_stale": _markdown_stale_scan(store),
            "secrets": _secrets_scan(store)}


# ------------------------------------------------------------- sleep / dream

def _dream_narrative(st: dict, counts: dict, woven: int = 0,
                     pair_totals: dict | None = None, empty: bool = False) -> str:
    """The user-facing 'dreaming' read-back (owner's framing 2026-06-14)."""
    when = "first dream" if st.get("last_consolidated") is None \
        else f"last dream {st['last_consolidated'][:10]}"
    if empty:
        return f"\U0001f4a4 FornixDB has no memories to dream about yet ({when})."
    if counts["total"] == 0 and not woven:
        return ("\U0001f4a4 FornixDB drifted off and found nothing to "
                f"reconcile — memories are tidy ({when}).")

    def plural(n, one, many):
        return f"{n} {one if n == 1 else many}"

    parts = []
    if counts.get("resolutions"):
        # the strongest signal: an older task memory a newer entry has closed —
        # supersede direction is already known (close the open one)
        parts.append(plural(counts["resolutions"],
                            "older note a newer one settles",
                            "older notes a newer one settles"))
    if counts["contradictions"]:
        # the headline: a later fix stored under a different title leaves the
        # stale one live; contradiction pairs surface exactly those
        parts.append(plural(counts["contradictions"],
                            "possible outdated memory to reconcile",
                            "possible outdated memories to reconcile"))
    if counts.get("reality"):
        # memory vs world: a live memory points at a file that isn't there
        parts.append(plural(counts["reality"],
                            "pointer to a missing file to verify",
                            "pointers to missing files to verify"))
    if counts.get("secrets"):
        # a credential in memory is reachable by every client that can recall
        parts.append(plural(counts["secrets"],
                            "memory that looks like it holds a credential",
                            "memories that look like they hold a credential"))
    if counts.get("markdown_stale"):
        # markdown vs timeline: a file's open PICKUP/NEXT block looks
        # overtaken by a later session the store captured passively
        parts.append(plural(counts["markdown_stale"],
                            "markdown note that looks overtaken",
                            "markdown notes that look overtaken"))
    if counts["associations"] and not woven:
        # the generative half: connections that didn't exist before the dream
        # (when woven, the woke-clause below reports them instead)
        backlog = (pair_totals or {}).get("associations", 0)
        parts.append(plural(counts["associations"],
                            "new connection to weave", "new connections to weave")
                     + (f" (of {backlog} found — weaving is purely additive and "
                        "is what lets the field cluster at all)"
                        if backlog > counts["associations"] else ""))
    if counts["merges"]:
        parts.append(plural(counts["merges"], "near-duplicate to merge",
                            "near-duplicates to merge"))
    if counts.get("chronic"):
        # the judgment half of push-noise: the floor already quiets these; the
        # dream asks whether they should keep living at all
        parts.append(plural(counts["chronic"],
                            "memory shown often but never used, to judge",
                            "memories shown often but never used, to judge"))
    if counts.get("reproject"):
        # the other root of cross-project noise: the label is wrong/missing
        parts.append(plural(counts["reproject"],
                            "mis-scoped memory to re-project",
                            "mis-scoped memories to re-project"))
    if counts["distill"]:
        parts.append(plural(counts["distill"], "session to distill",
                            "sessions to distill"))
    if counts["gists"]:
        parts.append(plural(counts["gists"], "gist to tidy", "gists to tidy"))
    if counts.get("topicless"):
        parts.append(plural(counts["topicless"], "memory with no topic",
                            "memories with no topic"))

    woke = (f" Wove {plural(woven, 'new connection', 'new connections')} while "
            "dreaming." if woven else "")
    tail = (" Review and apply — nothing else is changed on its own (§6.5)."
            if parts else "")
    lead = ("\U0001f4a4 FornixDB is dreaming… surfaced " + "; ".join(parts) + "."
            if parts else "\U0001f4a4 FornixDB dreamed.")
    return lead + woke + tail


def _superseded_count(store: MemoryStore) -> int:
    return store.conn.execute(
        "SELECT count(*) c FROM memory WHERE superseded_time IS NOT NULL"
    ).fetchone()["c"]


def wake_summary(store: MemoryStore, baseline: int) -> dict:
    """What the consolidation pass reconciled: the NET new superseded rows since
    the pass opened (`baseline` = the superseded count at open). A count delta,
    not a timestamp comparison, so it is exact even when many ops land in the
    same second (now_iso is second-granular). Supersede is the one healing move
    tracked — it covers outdated-fix supersedes AND near-duplicate merges; links,
    gist rewrites, and tags aren't counted (weaving is reported by the pass that
    did it)."""
    return {"reconciled": max(0, _superseded_count(store) - int(baseline))}


def _wake_narrative(applied: dict) -> str:
    def plural(n, one, many):
        return f"{n} {one if n == 1 else many}"
    parts = []
    if applied["reconciled"]:
        parts.append(plural(applied["reconciled"],
                            "outdated/duplicate memory reconciled",
                            "outdated/duplicate memories reconciled"))
    if applied["woven"]:
        parts.append(plural(applied["woven"], "new connection woven",
                            "new connections woven"))
    if not parts:
        return "\U0001f4a4 FornixDB woke — pass complete; nothing needed changing."
    return "\U0001f4a4 FornixDB woke — " + "; ".join(parts) + ". Pass complete."


def dream(store: MemoryStore, weave: bool = False, done: bool = False) -> dict:
    """Sleep/Dream mode (Design §13): a single user-visible consolidation pass.
    Wraps status() + propose() into a 'dream report' — cadence, counts, the
    worklist, and a narrated read-back.

    Two halves: PRUNING/healing (the AI reviews and applies the judgment moves —
    supersede an outdated memory, merge near-duplicates, set-gist a messy gist,
    distill a session — propose-not-dispose, §6.5) and the GENERATIVE half,
    ASSOCIATIONS: related-but-unlinked pairs the dream can connect with NEW
    'relates' links. Linking is non-destructive (it adds a relationship, never
    rewrites or removes a memory), so `weave=True` opts into making those links
    in the same pass and reports how many; default stays read-only/suggest.

    Headline of the healing half: a later fix stored under a different title
    leaves the stale original live and recallable — the contradiction pairs are
    exactly those candidates.

    A pass opens on the first dream() call and CLOSES on done=True ("wake"):
    the wake reports what was reconciled DURING the pass (wake_summary —
    supersedes/merges the AI applied between open and close) plus what it wove
    this call, resets the DUE clock (mark_done), and clears the pass marker. The
    narrative becomes the wake read-back instead of the entering one.

    Opening a pass also runs the one judgment-free housekeeping move: the push
    use-credit refresh (use_credit_refresh — `usefulness-scan --apply` in dream
    clothing), so the worklist's chronic-noise question is asked over current
    counts. Reported as `use_credit`; None when skipped (off, or no transcripts).

    Every dream also reads the telemetry back as a DIAL REPORT (dial_report):
    evidence-backed config suggestions — dissent shadow, the L5 gate readout,
    a lossless-floor verdict — reported as `dials`, never applied.

    Refused on a read-only store: consolidation is a maintenance operation, so a
    frozen (vendor-shipped read-only) store raises FrozenStoreError rather than
    proposing work that can never be applied."""
    store._check_writable()
    # A pass opens on the first dream() call and closes on done=True. Snapshot the
    # superseded-row count at open; the wake reports the NET delta — what was
    # reconciled DURING the pass — robust to same-second timestamp collisions and
    # never counting the store's prior supersede history.
    marker = get_config(store, "dream_pass_super0")
    credit = None
    suppression = None
    meta_collected = 0
    if marker is None:
        marker = str(_superseded_count(store))
        set_config(store, "dream_pass_super0", marker)
        # opening a pass refreshes the push use-credit BEFORE proposing, so the
        # chronic-noise list below runs on current counts, not stale ones
        credit = use_credit_refresh(store)
        # ...then re-classify chronic push-noise on those fresh counts: suppress
        # the never-referenced, redeem any that just earned a reference
        suppression = suppress_refresh(store)
        # ...and collect the per-session bookkeeping of sessions long ended.
        # Same class as the two above: mechanical, loses no knowledge. Reported
        # rather than silent, and best-effort — housekeeping never fails a pass.
        try:
            meta_collected = meta_gc(store, apply=True)["deleted"]
        except Exception:
            meta_collected = 0
    st = status(store)
    work = propose(store)
    woven = 0
    if weave:
        for a in work["associations"]:
            store.link(a["ids"][0], a["ids"][1], relation="relates")
            woven += 1
    counts = {k: len(work[k]) for k in ("distill", "gists", "merges",
                                        "contradictions", "associations",
                                        "resolutions", "reality", "chronic",
                                        "reproject", "markdown_stale",
                                        "topicless", "secrets")}
    counts["total"] = sum(counts.values())
    counts["woven"] = woven

    # the staleness flags become the standing set brief's one-liner reads —
    # each dream refreshes it, an empty scan clears it (best-effort: the
    # brief line is a convenience, never worth failing a pass over)
    try:
        from .markdown_stale import persist_flags
        persist_flags(store, work["markdown_stale"])
    except Exception:
        pass

    applied = None
    if done:  # "wake": report what was reconciled DURING the pass, then close it
        applied = wake_summary(store, marker)
        applied["woven"] = woven
        mark_done(store)
        store.conn.execute("DELETE FROM meta WHERE key = 'dream_pass_super0'")
        store.conn.commit()

    if done:
        narrative = _wake_narrative(applied)
        # nudge the (user-driven) healing: name the heal candidates still
        # standing so they don't silently slip past a closed pass. Never forces
        # a reconcile — a contradiction pair can be two legitimately distinct
        # memories; the decision is the AI's / owner's.
        # resolutions first: their supersede direction is already settled
        remaining = work["resolutions"] + work["contradictions"] + work["merges"]
        if remaining:
            one = len(remaining) == 1
            lines = [narrative,
                     f"{len(remaining)} outdated/duplicate pair{'' if one else 's'} "
                     f"still need{'s' if one else ''} a decision — supersede the "
                     "stale one (default: keep the newer), or accept a reviewed "
                     "pair as legitimately distinct with: link <a> <b> "
                     "--relation distinct:"]
            for mm in remaining[:5]:
                ids = mm["ids"]
                gmap = dict(zip(ids, mm["gists"]))
                # order older -> newer by recorded_time so the supersede
                # direction is unambiguous (default: the newer entry wins)
                rt = {r["id"]: (r["recorded_time"] or "") for r in
                      store.conn.execute(
                          "SELECT id, recorded_time FROM memory WHERE id IN "
                          f"({','.join('?' * len(ids))})", ids)}
                older, newer = sorted(ids, key=lambda i: rt.get(i, ""))
                lines.append(f"  supersede old=#{older} new=#{newer}: "
                             f"{gmap[older][:40]} -> {gmap[newer][:40]}")
            narrative = "\n".join(lines)
    else:
        narrative = _dream_narrative(st, counts, woven,
                                     work.get("pair_totals"),
                                     empty=store.conn.execute(
                                         "SELECT 1 FROM memory LIMIT 1").fetchone() is None)
    if credit:
        narrative += (f"\n(pass open: refreshed push use-credit from "
                      f"{credit['sessions']} transcript session"
                      f"{'' if credit['sessions'] == 1 else 's'} — "
                      f"{credit['credited']} of {credit['memories_scanned']} "
                      "pushed memories proven used downstream)")
    ap = (suppression or {}).get("applied") or {}
    if ap.get("newly_suppressed") or ap.get("redeemed"):
        narrative += (f"\n(pass open: push-noise scan — {ap['newly_suppressed']} "
                      f"memory(ies) muted, {ap['redeemed']} redeemed; "
                      f"{suppression.get('total_suppressed', 0)} suppressed total)")
    if meta_collected:
        narrative += (f"\n(pass open: collected {meta_collected} bookkeeping "
                      f"key(s) from sessions ended over {META_GC_KEEP_DAYS} "
                      "days ago — no memory touched)")
    # dial report: read the accrued telemetry back at the decision moment. The
    # scan-derived rules only have their honest inputs at pass open (credit);
    # the field-log rule reads on every call.
    dials = dial_report(store,
                        scan_channels=(credit or {}).get("by_channel"),
                        scan_outcomes=(credit or {}).get("outcomes"))
    if dials and not done:
        narrative += (f"\n🎛 {len(dials)} dial suggestion"
                      f"{'' if len(dials) == 1 else 's'} from the accrued "
                      "telemetry — evidence attached; nothing flipped (§6.5).")
    # perceptual worklist: watch() keeps the hot path model-free, so committed
    # keyframes land under a templated placeholder gist. Surface how many still
    # await a real caption — the model-bearing pass (`fornixdb recaption`, a
    # local VLM) is deliberately separate from this stdlib-only dream.
    from . import recaption
    awaiting_captions = recaption.pending_count(store)
    if awaiting_captions and not done:
        one = awaiting_captions == 1
        narrative += (f"\n👁 {awaiting_captions} watch keyframe{'' if one else 's'} "
                      f"still hold{'s' if one else ''} a templated placeholder — "
                      "run `recaption` with a local VLM to fill real captions.")
    return {"status": st, "counts": counts, "work": work, "woven": woven,
            "applied": applied, "use_credit": credit, "suppression": suppression,
            "meta_collected": meta_collected,
            "dials": dials, "awaiting_captions": awaiting_captions,
            "narrative": narrative}


def supersede_suggestion(store: MemoryStore, new_id: int, text: str,
                         kind: str, embedder=_UNSET) -> dict | None:
    """Write-time near-duplicate nudge: the proactive half of orphaned-fix
    prevention. After a NEW memory is stored under a fresh title, check whether
    it closely matches an EXISTING (non-superseded) memory of the SAME kind —
    i.e. it may be an UPDATE that should supersede the old one rather than
    silently create an orphan that leaves stale info recallable. Returns
    {id, gist, cosine} for the best such match, or None.

    Two nudges, returned with a `reason`:
      "near-duplicate" — same kind, near-duplicate band (NEAR_DUP_COSINE): may be
                         an UPDATE that should supersede rather than orphan.
      "resolves"       — this memory carries CLOSURE language (shipped/done/…) and
                         loosely matches an OLDER memory phrased as a TASK: it may
                         CLOSE that open task (Fix B, the write-time twin of the
                         dream pass's _resolution_scan). Cross-kind, looser band —
                         the language carries the precision the cosine can't.

    SUGGEST ONLY — never auto-supersedes: a high-similarity pair can still be
    two legitimately distinct memories, and only the writer knows. Model-free
    safe: with no embedder (or no stored vectors) it returns None, like the
    dream pass."""
    if embedder is _UNSET:      # the store's own choice: vectors off stays off
        embedder = store._resolve_embedder(None)
    if embedder is None or not text:
        return None
    try:
        from .vectors import similar
        matches = similar(store, embedder, text, limit=8)
        # 1) same-kind near-duplicate (the original nudge)
        for mid, cos in matches:
            if cos < NEAR_DUP_COSINE:
                break  # sorted best-first: nothing else qualifies for THIS band
            if mid == new_id:
                continue
            row = store.conn.execute(
                "SELECT id, gist, kind FROM memory WHERE id = ?", (mid,)).fetchone()
            if row and row["kind"] == kind:
                return {"id": row["id"], "gist": row["gist"],
                        "cosine": round(cos, 3), "reason": "near-duplicate"}
        # 2) lifecycle resolution: if THIS memory reads as closure, does it close
        #    an older task memory? cross-kind, RESOLUTION_COSINE band. Both
        #    lifecycle gates read the HEADLINE (gist + lede), not the full body
        #    (see _headline) — a long status memory that merely MENTIONS "shipped"
        #    deep in its detail no longer reads as a closure of some noun-sharing
        #    task, and an older memory that merely mentions "backlog" no longer
        #    reads as the open task being closed.
        new_row = store.conn.execute(
            "SELECT gist, detail, kind, source FROM memory WHERE id = ?",
            (new_id,)).fetchone()
        new_head = _headline(new_row["gist"], new_row["detail"]) if new_row else text
        if _closes(new_head):
            linked = {r[0] for r in store.conn.execute(
                "SELECT related_id FROM memory_link WHERE memory_id = ? UNION "
                "SELECT memory_id FROM memory_link WHERE related_id = ?",
                (new_id, new_id))}
            for mid, cos in matches:
                if cos < RESOLUTION_COSINE:
                    break
                if mid == new_id:
                    continue
                row = store.conn.execute(
                    "SELECT id, gist, detail, kind, source FROM memory WHERE id = ?",
                    (mid,)).fetchone()
                if row and not _lifecycle_pair_ok(
                        row["kind"], row["source"],
                        new_row["kind"] if new_row else kind,
                        new_row["source"] if new_row else None):
                    continue
                old_head = _headline(row["gist"], row["detail"]) if row else ""
                # At write time this note is printed for one memory with no
                # owner review, and in a store of a few long projects nearly
                # every pair clears the strong cosine. So unless the two are
                # linked, they must also share subject words whatever the
                # cosine (field note 2026-12-14: shared words alone fired).
                if row and mid not in linked and (
                        len(_subject_words(old_head) & _subject_words(new_head))
                        < RESOLUTION_MIN_SUBJECT_OVERLAP):
                    continue
                # an older memory whose own title already says it closed is
                # not an open task ("FIXED on branch …, planned as 1.16.0")
                if row and _closes(row["gist"]):
                    continue
                if row and _TASK_RE.search(old_head):
                    return {"id": row["id"], "gist": row["gist"],
                            "cosine": round(cos, 3), "reason": "resolves"}
        return None
    except Exception:
        return None
