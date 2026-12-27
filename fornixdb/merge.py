"""Merge one FornixDB store into another — the way a machine's memory moves
into a shared or hosted store without losing its history.

    fornixdb merge <source.db> [--into <target.db>] [--label NAME] [--dry-run]

What a merge keeps:
  * every memory, superseded (tombstoned) ones included, so `lineage` still
    reads true in the target;
  * supersede chains, links, topics, explicit feedback (irrelevant marks),
    usage counters, reminders and their delivery state, sessions, embeddings,
    and un-promoted jots;
  * original event and recorded times, so time recall finds merged rows on the
    dates they happened;
  * project aliases (`config project_aliases`), unioned into the target's —
    they describe the memories' labels, so they travel with them. Every other
    setting is the machine's own and stays behind.

Ids are not portable — each store numbers its own memories from #1 — so every
row is given a new id in the target and every reference to it is rewritten in
the same transaction.

Safe to run again. Each merged row records where it came from
(`merge_origin`: source store id + source row id), so a second run — or a run
after an interruption — skips what already arrived. A row whose content is
already in the target (the same session captured on two machines) is not
copied twice; it is mapped onto the existing row.

Provenance over trust: a merged row keeps its own `writer` if it has one and
is otherwise stamped with the source's label, so recall can say where it came
from. The source is never modified, except that a store without an identity
is given one (a single `store_uuid` row in its meta table) so a later merge of
the same store is recognized.

`--dry-run` performs the whole merge inside a transaction and rolls it back:
the counts it prints are exactly what a real run would do.
"""

from __future__ import annotations

import os
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .db import _setup, refuse_emptied
from .tiers import DetailReader, fold_cold

_UUID_KEY = "store_uuid"

# Columns a merge never copies verbatim: the id is re-assigned and the
# supersede pointer is remapped in a second pass.
_REMAPPED = {"id", "superseded_by"}


@dataclass
class MergeReport:
    source: str
    target: str
    label: str
    dry_run: bool
    memories: int = 0          # rows in the source
    inserted: int = 0          # new rows written to the target
    already: int = 0           # merged by an earlier run (skipped)
    duplicates: int = 0        # same content already in the target (mapped)
    tombstoned: int = 0        # inserted rows that are superseded in the source
    renamed: list = field(default_factory=list)   # (old name, new name)
    topics: int = 0
    links: int = 0
    feedback: int = 0
    embeddings: int = 0
    reminders: int = 0
    sessions: int = 0
    jots: int = 0
    aliases: int = 0           # project-alias labels added to the target
    need_embed: int = 0        # inserted rows with no vector in the target's model
    no_detail: int = 0         # inserted rows whose archived detail was not found

    def lines(self) -> list[str]:
        head = "DRY RUN — nothing written. " if self.dry_run else ""
        out = [f"{head}merge {self.source} -> {self.target}  (label: {self.label})",
               f"  memories in source: {self.memories}",
               f"  inserted:           {self.inserted}"
               + (f"  ({self.tombstoned} of them superseded history)"
                  if self.tombstoned else ""),
               f"  already merged:     {self.already}",
               f"  duplicate content:  {self.duplicates}  (mapped onto the existing row)",
               f"  topics {self.topics} · links {self.links} · feedback {self.feedback}"
               f" · embeddings {self.embeddings} · reminders {self.reminders}"
               f" · sessions {self.sessions} · jots {self.jots}"
               + (f" · aliases {self.aliases}" if self.aliases else "")]
        for old, new in self.renamed:
            out.append(f"  name taken in target: {old!r} kept as {new!r}")
        if self.no_detail:
            out.append(f"  {self.no_detail} inserted row(s) came without their detail: the "
                       "source's archive files (<store name>.archive) were not beside it")
        if self.need_embed:
            out.append(f"  {self.need_embed} inserted row(s) have no vector in the "
                       "target's model — run `fornixdb embed` on the target")
        return out


def _snapshot(path: Path, sync: bool = False) -> sqlite3.Connection:
    """A private, consistent, in-memory copy of the source, brought up to the
    current schema. Reading the copy means the merge never migrates, locks
    for long, or otherwise writes to the source store."""
    refuse_emptied(path)
    src = sqlite3.connect(str(path))
    try:
        mem = sqlite3.connect(":memory:")
        src.backup(mem)
    finally:
        src.close()
    if not sync:              # a sync page carries its detail in the rows
        fold_cold(mem, path, beside_only=True)
    mem.row_factory = sqlite3.Row
    _setup(mem)
    return mem


def store_uuid(conn: sqlite3.Connection, *, create: bool = True) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?",
                       (_UUID_KEY,)).fetchone()
    if row:
        return row[0]
    if not create:
        return None
    new = str(uuid.uuid4())
    conn.execute("INSERT INTO meta(key, value) VALUES (?, ?)", (_UUID_KEY, new))
    conn.commit()
    return new


def _source_identity(path: Path, dry_run: bool = False) -> str:
    """The source store's stable id, created in place on first merge. If the
    source can't be written (read-only media), fall back to an id derived from
    its oldest rows, which is stable across copies of the same store. A dry run
    writes nothing: a store with no id yet was never merged anywhere."""
    refuse_emptied(path)
    conn = sqlite3.connect(str(path))
    try:
        if dry_run:
            try:
                return store_uuid(conn, create=False) or "none yet"
            except sqlite3.Error:
                return "none yet"
        conn.execute("CREATE TABLE IF NOT EXISTS meta "
                     "(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        return store_uuid(conn)
    except sqlite3.Error:
        import hashlib
        h = hashlib.sha256()
        for r in conn.execute("SELECT recorded_time, gist FROM memory "
                              "ORDER BY id LIMIT 50"):
            h.update(f"{r[0]}\x1f{r[1]}\x1e".encode())
        return "derived-" + h.hexdigest()[:32]
    finally:
        conn.close()


def _content_key(r) -> tuple:
    return (r["kind"], r["event_time"], r["gist"])


def _same_memory(a, b) -> bool:
    """Do two rows that a row number ties together hold one memory? A store that
    went back to a backup gives its numbers out a second time, so a number alone
    proves nothing. The time of recording survives an edit made in place; the
    content is the same where equal rows were folded together."""
    return a["recorded_time"] == b["recorded_time"] or _content_key(a) == _content_key(b)


_ID_COLS = "recorded_time, kind, event_time, gist"


def recorded_then(c, store: str, row: int) -> str | None:
    """When row `row` of `store` was recorded, if `c` paired it by its text."""
    try:
        r = c.execute("SELECT recorded FROM merge_same WHERE source_store = ? "
                      "AND source_row = ?", (store, row)).fetchone()
    except sqlite3.OperationalError:            # a page from an older version
        return None
    return r[0] if r else None


def note_pair(t, store: str, row: int, mid: int, recorded: str) -> None:
    """Remember that row `row` of `store`, recorded at `recorded`, is #mid here."""
    t.execute("INSERT OR REPLACE INTO merge_origin(source_store, source_row, memory_id) "
              "VALUES (?, ?, ?)", (store, row, mid))
    t.execute("INSERT OR REPLACE INTO merge_same(source_store, source_row, recorded) "
              "SELECT ?, ?, ? FROM memory WHERE id = ? AND recorded_time <> ?",
              (store, row, recorded, mid, recorded))


def same_rows(src, t, pairs, *, src_id: str | None = None, t_id: str | None = None) -> dict:
    """Of `pairs` {row of `src`: row of `t`}, those that are one memory. A row
    missing on either side is not judged, and stays. `src_id`: the pairs are
    `t`'s own, about rows of that store; `t_id`: they are `src`'s, about rows of
    `t`. Either way a pair made by content also holds by its time of recording."""
    out = {}
    for sid, mid in pairs.items():
        a, b = ([dict(zip(_ID_COLS.split(", "), r)) for r in c.execute(
            f"SELECT {_ID_COLS} FROM memory WHERE id = ?", (i,))]
            for c, i in ((src, sid), (t, mid)))
        if not a or not b or _same_memory(a[0], b[0]) \
                or (src_id and recorded_then(t, src_id, sid) == a[0]["recorded_time"]) \
                or (t_id and recorded_then(src, t_id, mid) == b[0]["recorded_time"]):
            out[sid] = mid
    return out


def _retired(r) -> bool:
    return r["superseded_time"] is not None or r["superseded_by"] is not None


class _Held:
    """The target's rows by content, to recognise a memory that is here already.
    A live memory and a retired one are never the same row, whatever their text:
    folding them together retired the live one."""

    def __init__(self, t, loose: bool):
        self.t, self.loose = t, loose
        self.rows: dict[tuple, list] = {}
        self.detail = DetailReader(t, t.execute("PRAGMA database_list").fetchone()[2])
        for r in t.execute("SELECT id, kind, event_time, gist, retention_tier, "
                           "superseded_by, superseded_time FROM memory ORDER BY id"):
            self.add(r, r["id"], here=True)

    def add(self, r, mid: int, here: bool = False) -> None:
        self.rows.setdefault(_content_key(r), []).append((mid, _retired(r), here))

    def find(self, r, detail: str | None) -> int | None:
        fallback = None
        for mid, retired, here in self.rows.get(_content_key(r), ()):
            same = retired == _retired(r)
            if not same and not (self.loose and here):
                continue
            d = self.t.execute("SELECT detail, retention_tier FROM memory WHERE id = ?",
                               (mid,)).fetchone()
            mine = d[0] if d[0] is not None or d[1] == "hot" else self.detail.get(mid)
            if (mine or "") != (detail or ""):
                continue
            if same:
                return mid
            fallback = fallback or mid
        return fallback


def merge_stores(source: str | os.PathLike, target_conn: sqlite3.Connection,
                 *, label: str | None = None, dry_run: bool = False,
                 target_name: str = "target", sync: bool = False,
                 keep_journal: bool = True, loose: bool = False,
                 sent_by: str | None = None) -> MergeReport:
    """Merge the store at `source` into the open target connection. One
    transaction: it all lands or none of it does.

    `sync=True` is for local-first sync (sync.py), where both stores hold the
    SAME memories over time: a row merged before still takes on what happened
    to it since (superseded, reminder delivered). `keep_journal=False` keeps
    this merge out of the target's sync journal, so rows fetched from a server
    are not sent straight back to it. `loose` is for a page from a server too
    old to say which rows came from here: those can only be known by content,
    whatever happened to them since. `sent_by` (a server taking a computer's
    upload): note that computer on new rows that name another writer."""
    spath = Path(source).expanduser()
    if not spath.exists():
        raise FileNotFoundError(f"no store at {spath}")
    label = label or spath.stem
    rep = MergeReport(str(spath), target_name, label, dry_run)

    frozen = target_conn.execute(
        "SELECT value FROM meta WHERE key = 'frozen'").fetchone()
    if frozen and str(frozen[0]).lower() not in ("0", "off", "false", ""):
        from .core import FrozenStoreError
        raise FrozenStoreError("target store is frozen (read-only) — "
                               "`config frozen off` to unfreeze")

    src_id = _source_identity(spath, dry_run)
    tgt_id = store_uuid(target_conn, create=not dry_run)
    if src_id == tgt_id:
        raise ValueError("source and target are the same store")
    src = _snapshot(spath, sync)
    t = target_conn
    try:
        t.execute("BEGIN IMMEDIATE")
        from .sync import has_journal, journal_max
        journaled = has_journal(t)
        j0 = journal_max(t) if journaled else 0
        loose = loose and not src.execute(
            "SELECT 1 FROM meta WHERE key = 'delta_origins'").fetchone()
        idmap = _merge_memories(src, t, src_id, label, rep, spath,
                                tgt_id if sync else None, loose)
        if sent_by:
            t.executemany("INSERT OR REPLACE INTO memory_sent_by(memory_id, sent_by, writer) "
                          "SELECT id, ?, writer FROM memory WHERE id = ? AND writer <> ?",
                          [(sent_by, mid, sent_by) for mid in rep._inserted.values()])
        if sync:
            _sync_state(src, t, idmap, src_id, rep)
        _merge_side_tables(src, t, idmap, rep, sync=sync,
                           journaled=journaled, fetched=not keep_journal)
        _merge_aliases(src, t, rep)
        if journaled and not keep_journal:
            t.execute("DELETE FROM sync_journal WHERE seq > ?", (j0,))
        if dry_run:
            t.rollback()
        else:
            t.commit()
    except BaseException:
        t.rollback()
        raise
    finally:
        src.close()
    return rep


def _merge_memories(src, t, src_id: str, label: str, rep: MergeReport, spath: Path,
                    tgt_id: str | None = None, loose: bool = False) -> dict:
    """Copy memory rows; return {source id: target id} for every source row
    (inserted, already merged, or mapped onto a duplicate)."""
    origins = {r[0]: r[1] for r in t.execute(
        "SELECT source_row, memory_id FROM merge_origin WHERE source_store = ?",
        (src_id,))}
    ids = {r[0] for r in src.execute("SELECT id FROM memory")}
    origins = {s: m for s, m in origins.items() if s in ids}
    good = same_rows(src, t, origins, src_id=src_id)
    t.executemany("DELETE FROM merge_origin WHERE source_store = ? AND source_row = ?",
                  [(src_id, s) for s in origins if s not in good])
    origins = good
    # pairs made by content before merge_same existed: while the texts still agree
    t.executemany("INSERT OR IGNORE INTO merge_same(source_store, source_row, recorded) "
                  "SELECT ?, ?, ? FROM memory WHERE id = ? AND recorded_time <> ?",
                  [(src_id, s, w, good[s], w) for s, w in src.execute(
                      "SELECT id, recorded_time FROM memory").fetchall() if s in good])
    if tgt_id:                # rows the source says it got from this very store
        for r in src.execute("SELECT o.memory_id, o.source_row, m.recorded_time "
                             "FROM merge_origin o JOIN memory m ON m.id = o.memory_id "
                             "WHERE o.source_store = ? ORDER BY o.source_row",
                             (tgt_id,)).fetchall():
            if r[0] not in origins and t.execute(
                    "SELECT 1 FROM memory WHERE id = ?", (r[1],)).fetchone() \
                    and same_rows(src, t, {r[0]: r[1]}, t_id=tgt_id):
                origins[r[0]] = r[1]
                note_pair(t, src_id, r[0], r[1], r[2])
    held = _Held(t, loose)
    tiered = None if tgt_id else DetailReader(src, spath, beside_only=True)
    names = {r[0] for r in t.execute(
        "SELECT name FROM memory WHERE name IS NOT NULL")}

    tcols = [r[1] for r in t.execute("PRAGMA table_info(memory)")]
    scols = {r[1] for r in src.execute("PRAGMA table_info(memory)")}
    cols = [c for c in tcols if c in scols and c not in _REMAPPED]
    insert = (f"INSERT INTO memory ({', '.join(cols)}) "
              f"VALUES ({', '.join('?' for _ in cols)})")

    idmap: dict[int, int] = {}
    inserted: dict[int, int] = {}      # source id -> new target id
    for r in src.execute("SELECT * FROM memory ORDER BY id"):
        rep.memories += 1
        sid = r["id"]
        if sid in origins:
            idmap[sid] = origins[sid]
            rep.already += 1
            continue
        detail = r["detail"]
        if detail is None and r["retention_tier"] != "hot":
            detail = tiered.get(sid) if tiered else None
        dup = held.find(r, detail)
        if dup is not None:
            idmap[sid] = dup
            rep.duplicates += 1
        else:
            vals = {c: r[c] for c in cols}
            # the archive stays behind, so the copy carries its detail itself
            if r["detail"] is None and r["retention_tier"] != "hot":
                rep.no_detail += detail is None
            vals.update(detail=detail, retention_tier="hot")
            if not vals.get("writer"):
                vals["writer"] = label
            if vals.get("name") and vals["name"] in names:
                new = f"{vals['name']}@{label}"
                n = 2
                while new in names:
                    new = f"{vals['name']}@{label}-{n}"
                    n += 1
                rep.renamed.append((vals["name"], new))
                vals["name"] = new
            if vals.get("name"):
                names.add(vals["name"])
            cur = t.execute(insert, [vals[c] for c in cols])
            idmap[sid] = inserted[sid] = cur.lastrowid
            held.add(r, cur.lastrowid)
            rep.inserted += 1
        note_pair(t, src_id, sid, idmap[sid], r["recorded_time"])

    # Second pass: supersede pointers, only on rows this run created — an
    # existing target row's history is the target's, never rewritten here.
    for sid, tid in inserted.items():
        r = src.execute("SELECT superseded_by FROM memory WHERE id = ?",
                        (sid,)).fetchone()
        if r["superseded_by"] is not None:
            rep.tombstoned += 1
            t.execute("UPDATE memory SET superseded_by = ? WHERE id = ?",
                      (_successor(src, idmap, r["superseded_by"], tid), tid))
    rep._inserted = inserted        # for the side-table pass
    return idmap


def _successor(src, idmap: dict, sid: int, tid: int) -> int | None:
    """The target's row for the successor `sid` of the row that became `tid`.
    Two retired editions with the same text are one row here, which must not
    end up replacing itself: go on to the first edition that is another row."""
    seen = set()
    while sid is not None and sid not in seen:
        if idmap.get(sid) != tid:
            return idmap.get(sid)
        seen.add(sid)
        nxt = src.execute("SELECT superseded_by FROM memory WHERE id = ?", (sid,)).fetchone()
        sid = nxt[0] if nxt else None
    return None


def _sync_state(src, t, idmap: dict, src_id: str, rep: MergeReport) -> None:
    """Carry what happened to already-shared rows: a supersede, a forget, a
    delivered reminder. Only ever forward (a tombstone is never lifted, a delivered
    reminder never re-armed), so two machines converge whatever the order."""
    retired = []
    for r in src.execute("SELECT id, superseded_by, superseded_time FROM memory "
                         "WHERE superseded_by IS NOT NULL"):
        mid, new = idmap.get(r[0]), idmap.get(r[1])
        if mid is None or new is None or mid == new:
            continue
        if t.execute("UPDATE memory SET superseded_by = ?, superseded_time = "
                     "COALESCE(superseded_time, ?) WHERE id = ? AND superseded_by IS NULL",
                     (new, r[2], mid)).rowcount:
            retired.append(mid)
    for mid in retired:
        _hand_over_name(t, mid)
    # A forget is a tombstone with nothing in its place. When several source rows
    # were mapped onto one row here (same content), forgetting one of them is
    # tidying up duplicates: the row goes only when every one of them is retired.
    gone = {r[0]: r[1] for r in src.execute(
        "SELECT id, superseded_time FROM memory WHERE superseded_time IS NOT NULL")}
    for r in src.execute("SELECT id FROM memory WHERE superseded_by IS NULL "
                         "AND superseded_time IS NOT NULL").fetchall():
        mid = idmap.get(r[0])
        if mid is None or any(o[0] not in gone for o in t.execute(
                "SELECT source_row FROM merge_origin WHERE source_store = ? "
                "AND memory_id = ?", (src_id, mid))):
            continue
        t.execute("UPDATE memory SET superseded_time = ? WHERE id = ? "
                  "AND superseded_time IS NULL", (gone[r[0]], mid))
    # A forgotten memory hands its name on, as it does in the store it came from
    for name, filed in rep.renamed:
        if t.execute("SELECT 1 FROM memory WHERE name = ? AND superseded_time IS NOT NULL",
                     (name,)).fetchone() and t.execute(
                     "SELECT 1 FROM memory WHERE name = ?", (filed,)).fetchone():
            t.execute("UPDATE memory SET name = NULL WHERE name = ?", (name,))
            t.execute("UPDATE memory SET name = ? WHERE name = ?", (name, filed))
    for r in src.execute("SELECT memory_id, delivered_at, deliveries, last_delivery "
                         "FROM prospective WHERE delivered_at IS NOT NULL"):
        mid = idmap.get(r[0])
        if mid is None:
            continue
        t.execute("UPDATE prospective SET delivered_at = ?, deliveries = MAX(deliveries, ?), "
                  "last_delivery = COALESCE(last_delivery, ?) "
                  "WHERE memory_id = ? AND delivered_at IS NULL", (r[1], r[2], r[3], mid))


def _filed_after(mine: str, name: str) -> str | None:
    """The name@label that `mine` was filed under, when `mine` is the next
    version of a row filed as `name`; None when the two are unrelated names."""
    if "@" not in name:
        return None
    if re.fullmatch(re.escape(name) + r"-\d+", mine):       # x@pc, x@pc-2
        return name
    stem = re.sub(r"-\d+$", "", name)                       # x@pc-2, x@pc-3
    if "@" in stem and re.fullmatch(re.escape(stem) + r"-\d+", mine):
        return stem
    return None


def _leads_to(t, mid: int, target: int) -> bool:
    """Does the supersede chain from `mid` reach `target`?"""
    seen = set()
    while mid is not None and mid not in seen:
        if mid == target:
            return True
        seen.add(mid)
        mid = t.execute("SELECT superseded_by FROM memory WHERE id = ?", (mid,)).fetchone()[0]
    return False


def _hand_over_name(t, old: int) -> None:
    """A supersede moves the name to the new version; do the same here, or the
    name would keep answering with the outdated memory. It goes to the newest
    row of the chain, which either has no name or was filed as name@label
    because the old row still held the name when it arrived. A row that itself
    was filed as name@label has its next version filed as name@label-2, so that
    counts as the same name, and the plain name@label is what moves on."""
    name = t.execute("SELECT name FROM memory WHERE id = ?", (old,)).fetchone()[0]
    if not name:
        return
    new, seen = old, {old}
    while True:
        nxt = t.execute("SELECT superseded_by FROM memory WHERE id = ?", (new,)).fetchone()[0]
        if nxt is None or nxt in seen:
            break
        new = nxt
        seen.add(nxt)
    mine = t.execute("SELECT name FROM memory WHERE id = ?", (new,)).fetchone()[0]
    if new == old:
        return
    filed = _filed_after(mine, name) if mine else None
    if filed and filed != name:
        # Stores synced before this was fixed left name@label on the first version
        holder = t.execute("SELECT id FROM memory WHERE name = ?", (filed,)).fetchone()
        if holder and _leads_to(t, holder[0], new):
            old, name = holder[0], filed
    elif not filed and mine is not None and not mine.startswith(name + "@"):
        return
    t.execute("UPDATE memory SET name = NULL WHERE id = ?", (old,))
    t.execute("UPDATE memory SET name = ? WHERE id = ?", (name, new))


def _merge_side_tables(src, t, idmap: dict, rep: MergeReport, *,
                       sync: bool = False, journaled: bool = False,
                       fetched: bool = False) -> None:
    inserted = rep._inserted
    del rep._inserted

    # Topics: by name, onto every mapped row (INSERT OR IGNORE = idempotent).
    tid_by_name = {r[1]: r[0] for r in t.execute("SELECT id, name FROM topic")}
    for r in src.execute("SELECT mt.memory_id, tp.name FROM memory_topic mt "
                         "JOIN topic tp ON tp.id = mt.topic_id"):
        mid = idmap.get(r[0])
        if mid is None:
            continue
        tp = tid_by_name.get(r[1])
        if tp is None:
            tp = t.execute("INSERT INTO topic(name) VALUES (?)", (r[1],)).lastrowid
            tid_by_name[r[1]] = tp
        rep.topics += t.execute("INSERT OR IGNORE INTO memory_topic VALUES (?, ?)",
                                (mid, tp)).rowcount

    def side(name):
        return src.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                           "AND name = ?", (name,)).fetchone()

    def replaced(a, b, relation):          # is this link the record of a replacement?
        return relation == "supersedes" and t.execute(
            "SELECT 1 FROM memory WHERE id = ? AND superseded_by = ?", (b, a)).fetchone()

    # A link taken back here stays away, unless the sender made it anew, knowing
    # of the removal: one that has not heard of it yet doesn't undo it.
    gone, made, read, before = {}, set(), 0, 0
    if sync and journaled:
        from .sync import journal_max, new_links, removed_links
        before = journal_max(t)              # what this delta adds comes after
        gone = removed_links(t)
        if gone and side("sync_linked"):
            made = {tuple(r) for r in src.execute(
                "SELECT memory_id, related_id, relation FROM sync_linked")}
            r = src.execute("SELECT value FROM meta WHERE key = 'delta_read'").fetchone()
            read = int(r[0]) if r else 0
    for r in src.execute("SELECT memory_id, related_id, relation FROM memory_link"):
        a, b = idmap.get(r[0]), idmap.get(r[1])
        if a is None or b is None or a == b:
            continue
        cut = gone.get((a, b, r[2]))
        if cut is not None and not (tuple(r) in made and cut <= read) \
                and not replaced(a, b, r[2]):
            continue
        rep.links += t.execute("INSERT OR IGNORE INTO memory_link VALUES (?, ?, ?)",
                               (a, b, r[2])).rowcount

    for r in src.execute("SELECT memory_id, query, model, vector, created, retracted "
                         "FROM recall_feedback"):
        mid = idmap.get(r[0])
        if mid is None:
            continue
        rep.feedback += t.execute(
            "INSERT OR IGNORE INTO recall_feedback"
            "(memory_id, query, model, vector, created, retracted) "
            "VALUES (?, ?, ?, ?, ?, ?)", (mid, *tuple(r)[1:])).rowcount
        if sync and r[5]:                # taken back there since
            t.execute("UPDATE recall_feedback SET retracted = ? WHERE memory_id = ? "
                      "AND query = ? AND retracted IS NULL", (r[5], mid, r[1]))
    if sync and src.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                            "AND name = 'sync_untag'").fetchone():
        for r in src.execute("SELECT memory_id, topic FROM sync_untag").fetchall():
            if idmap.get(r[0]) is not None:
                t.execute("DELETE FROM memory_topic WHERE memory_id = ? AND topic_id = "
                          "(SELECT id FROM topic WHERE name = ?)", (idmap[r[0]], r[1]))

    if sync and side("sync_unlink"):
        # one made here again since, and not sent yet, is newer than what was fetched
        again = new_links(t) if fetched and journaled else set()
        # A removal says how far its sender had read this store's journal when
        # it first sent it. Sent again after a lost answer, it leaves alone a
        # link another store has made again since.
        dated = "read" in {c[1] for c in src.execute("PRAGMA table_info(sync_unlink)")}
        rows = src.execute("SELECT memory_id, related_id, relation, "
                           + ("read" if dated else "NULL") + " FROM sync_unlink").fetchall()
        since = {}
        reads = [int(r[3]) for r in rows if r[3] is not None]
        if reads and journaled and not fetched:
            from .sync import _link_rows
            for seq, mid, what in t.execute(
                    "SELECT seq, memory_id, what FROM sync_journal WHERE seq > ? "
                    "AND seq <= ? AND what LIKE 'link:%' ORDER BY seq",
                    (min(reads), before)):
                for k in _link_rows([(mid, what)], "link:"):
                    since[k] = seq
        for r in rows:
            x = (idmap.get(r[0]), idmap.get(r[1]), r[2])
            if r[3] is not None and since.get(x, 0) > int(r[3]):
                continue
            if x not in again and not replaced(*x):
                t.execute("DELETE FROM memory_link WHERE memory_id = ? AND related_id = ? "
                          "AND relation = ?", x)

    # Per-row companions: only for rows this run created (a duplicate already
    # has its own vectors / reminder state in the target). In sync, a row can
    # arrive first as a bare reference (a supersede or link target on an
    # earlier page) and its vectors on a later page: fill in what's missing.
    for sid, mid in (idmap if sync else inserted).items():
        for r in src.execute("SELECT chunk, model, dim, vector FROM embedding "
                             "WHERE memory_id = ?", (sid,)):
            rep.embeddings += t.execute(
                "INSERT OR IGNORE INTO embedding(memory_id, chunk, model, dim, vector) "
                "VALUES (?, ?, ?, ?, ?)", (mid, *tuple(r))).rowcount
        for r in src.execute("SELECT model, dim, vector FROM modal_embedding "
                             "WHERE memory_id = ?", (sid,)):
            t.execute("INSERT OR IGNORE INTO modal_embedding(memory_id, model, dim, vector) "
                      "VALUES (?, ?, ?, ?)", (mid, *tuple(r)))
        p = src.execute("SELECT due, delivered_at, urgent, deliveries, last_delivery "
                        "FROM prospective WHERE memory_id = ?", (sid,)).fetchone()
        if p:
            rep.reminders += t.execute(
                "INSERT OR IGNORE INTO prospective"
                "(memory_id, due, delivered_at, urgent, deliveries, last_delivery) "
                "VALUES (?, ?, ?, ?, ?, ?)", (mid, *tuple(p))).rowcount

    for r in src.execute("SELECT id, project, started, ended, source, source_ref "
                         "FROM session"):
        rep.sessions += t.execute("INSERT OR IGNORE INTO session VALUES (?, ?, ?, ?, ?, ?)",
                                  tuple(r)).rowcount

    have = {(r[0], r[1]) for r in t.execute("SELECT note, created FROM candidate")}
    for r in src.execute("SELECT note, session_id, created FROM candidate "
                         "WHERE promoted IS NULL"):
        if (r[0], r[2]) in have:
            continue
        t.execute("INSERT INTO candidate(note, session_id, created) VALUES (?, ?, ?)",
                  tuple(r))
        rep.jots += 1

    # Which model does the target embed with? Its most common one.
    m = t.execute("SELECT model FROM embedding GROUP BY model "
                  "ORDER BY COUNT(*) DESC LIMIT 1").fetchone()
    if m and inserted:
        ids = list(inserted.values())
        have_vec = 0
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            have_vec += t.execute(
                f"SELECT COUNT(DISTINCT memory_id) FROM embedding WHERE model = ? "
                f"AND memory_id IN ({','.join('?' for _ in chunk)})",
                (m[0], *chunk)).fetchone()[0]
        rep.need_embed = len(ids) - have_vec


class _ConnView:
    """Just enough of a store for the config readers: a `.conn`."""
    def __init__(self, conn):
        self.conn = conn


def _merge_aliases(src, t, rep: MergeReport) -> None:
    """Union the source's project-alias groups into the target's. The target's
    order wins (its first label stays canonical); a source group that touches
    no target group is appended whole."""
    from .context import _norm, ordered_alias_groups
    sgroups = ordered_alias_groups(_ConnView(src))
    if not sgroups:
        return
    groups = ordered_alias_groups(_ConnView(t))
    for sg in sgroups:
        keys = {_norm(x) for x in sg}
        hits = [g for g in groups if keys & {_norm(x) for x in g}]
        if not hits:
            groups.append(list(sg))
            rep.aliases += len(sg)
            continue
        home = hits[0]
        for other in hits[1:]:              # the source says these are one project
            seen = {_norm(x) for x in home}
            home.extend(x for x in other if _norm(x) not in seen)
            groups.remove(other)
            rep.aliases += 1
        have = {_norm(x) for x in home}
        for lab in sg:
            if _norm(lab) not in have:
                home.append(lab)
                have.add(_norm(lab))
                rep.aliases += 1
    if rep.aliases:
        value = "; ".join(g[0] + "=" + ",".join(g[1:]) for g in groups)
        t.execute("INSERT INTO meta(key, value) VALUES ('project_aliases', ?) "
                  "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (value,))
