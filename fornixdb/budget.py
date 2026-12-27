"""Disk budget + boundary policy (Design §13.2, FornixDB #136).

Never-delete remains the default: with no `disk_budget_mb` set, nothing in
this module ever runs. A user-set budget caps the store's TOTAL on-disk
footprint — db file + WAL/SHM + cold archives (embeddings live inside the db)
— sized to the device: 1 TB on a workstation, MBs on a microcontroller.

When the cap is hit, mechanical tier escalation runs first (compress before
any forgetting). If that can no longer fit the budget, the per-store boundary
policy decides:

  freeze (default) — the store stops accepting new memories; everything
                     already stored stays fully recallable.
  prune            — true deletion of the lowest-effective-salience memories,
                     the way a person forgets old unused things to make room
                     for new ones. Choosing prune is the owner's explicit
                     consent to forgetting; it is the ONLY true delete in
                     FornixDB.

Prune order: tombstoned rows first, then live episodic, then semantic and
reference, feedback last (owner rules are load-bearing) — by effective
salience within each class, oldest first on ties.

`frozen` is also a standalone per-store setting independent of any cap
(`config frozen on`): a vendor may ship a curated read-only memory DB. It is
policy, not security — a vendor needing hard guarantees also ships the file
without write permission.

Everything here is algorithmic (effective salience + file sizes); no vector
model is required (§6.3 — cap enforcement works on AI-less endpoints).
"""

from __future__ import annotations

import gzip
import json
import os
from pathlib import Path

from .core import DiskBudgetExceededError, MemoryStore
from .db import _restrict_to_owner_path, refuse_emptied
from .multistore import get_config
from .tiers import archive_dir_for, cold_file, tier_down

POLICIES = ("freeze", "prune")
DEFAULT_POLICY = "freeze"     # prune requires the owner's explicit consent
PRUNE_HEADROOM = 0.9          # prune to 90% of budget so the boundary doesn't thrash
PRUNE_BATCH = 25

# prune priority classes (lower = forgotten first)
_KIND_CLASS = {"episodic": 1, "semantic": 2, "reference": 2, "feedback": 3}


def _store_files(store: MemoryStore) -> tuple[Path, list[Path]]:
    db = Path(store.conn.execute("PRAGMA database_list").fetchone()[2])
    files = [db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")]
    files += sorted(archive_dir_for(db).glob("*.jsonl.gz"))
    return db, files


def footprint_bytes(store: MemoryStore) -> dict:
    """Total on-disk footprint: db + WAL/SHM + cold archive files."""
    db, files = _store_files(store)
    out = {"db": 0, "wal": 0, "archive": 0}
    for f in files:
        if not f.exists():
            continue
        size = f.stat().st_size
        if f == db:
            out["db"] = size
        elif f.suffix == ".gz":
            out["archive"] += size
        else:
            out["wal"] += size
    out["total"] = out["db"] + out["wal"] + out["archive"]
    return out


def store_bytes(store: MemoryStore) -> int:
    """The size this store settles at: its database pages, with the write-ahead
    log folded in, plus the cold archive. Decisions about forgetting use this
    and never the file sizes: a log that cannot be emptied yet (another program
    is reading) is not memory, and deleting memories only makes it grow."""
    pages = store.conn.execute("PRAGMA page_count").fetchone()[0]
    size = store.conn.execute("PRAGMA page_size").fetchone()[0]
    shm = _store_files(store)[0]
    shm = shm.with_name(shm.name + "-shm")     # there while the store is open
    return (pages * size + footprint_bytes(store)["archive"]
            + (min(shm.stat().st_size, 32768) if shm.exists() else 0))


_FLOOR: list[int] = []


def floor_bytes() -> int:
    """What a store with no memories at all takes up."""
    if not _FLOOR:
        import sqlite3
        from .db import _setup
        c = sqlite3.connect(":memory:")
        try:
            c.row_factory = sqlite3.Row
            _setup(c)
            _FLOOR.append(c.execute("PRAGMA page_count").fetchone()[0]
                          * c.execute("PRAGMA page_size").fetchone()[0])
        finally:
            c.close()
    return _FLOOR[0]


def budget_bytes(store: MemoryStore) -> float | None:
    raw = get_config(store, "disk_budget_mb")
    try:
        mb = float(raw)
        return mb * 1e6 if mb > 0 else None
    except (TypeError, ValueError):
        return None


def policy(store: MemoryStore) -> str:
    val = get_config(store, "budget_policy", DEFAULT_POLICY)
    return val if val in POLICIES else DEFAULT_POLICY


def status(store: MemoryStore) -> dict:
    fp = footprint_bytes(store)
    b = budget_bytes(store)
    return {
        "footprint_mb": {k: round(v / 1e6, 3) for k, v in fp.items()},
        "budget_mb": round(b / 1e6, 3) if b else None,
        "policy": policy(store),
        "frozen": store.frozen(),
        "over_budget": bool(b and store_bytes(store) > b),
    }


def _path_footprint(db: Path) -> float:
    """On-disk MB for one store by path alone (no db open, no migration)."""
    total = 0
    for f in [db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm"),
              *sorted(archive_dir_for(db).glob("*.jsonl.gz"))]:
        if f.exists():
            total += f.stat().st_size
    return round(total / 1e6, 3)


def machine_usage() -> dict:
    """Every FornixDB store on this machine (the registry each store joins on
    open, plus the shared tier): label, size, memory count — and the total.
    Labels come from each store's `store_label` config; sizes are file stats,
    counts via a read-only peek that never migrates or locks a live store.
    Registry entries whose files are gone are pruned."""
    import json as _json
    import sqlite3
    from .db import (_read_path_list, _write_path_list, registry_ignore_path,
                     registry_path)
    from .multistore import shared_db_path

    reg = registry_path()
    paths: list[str] = []
    if reg and reg.exists():
        try:
            paths = _json.loads(reg.read_text() or "[]")
        except Exception:
            paths = []
    sp = str(shared_db_path().resolve()) if shared_db_path().exists() else None
    if sp and sp not in paths:
        paths.append(sp)
    # Forgotten paths are excluded here too, not only at registration: the
    # shared tier is added above without consulting the registry, and a store
    # registered by an older version is already in the file.
    forgotten = _read_path_list(registry_ignore_path())
    if forgotten:
        paths = [x for x in paths if x not in forgotten]

    stores, total = [], 0.0
    for p in sorted(set(paths)):
        db = Path(p)
        if not db.exists():
            continue  # moved/deleted → dropped from the registry below
        entry = {"path": p, "mb": _path_footprint(db),
                 "label": "shared tier" if p == sp else db.stem,
                 "memories": None}
        try:
            refuse_emptied(db)
            ro = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            row = ro.execute(
                "SELECT value FROM meta WHERE key = 'store_label'").fetchone()
            if row and p != sp:
                entry["label"] = row[0]
            entry["memories"] = ro.execute(
                "SELECT count(*) FROM memory").fetchone()[0]
            ro.close()
        except Exception:
            pass  # locked or foreign file: sizes still count
        total += entry["mb"]
        stores.append(entry)

    if reg and reg.exists():
        try:  # prune entries whose files are gone (keep the registry tidy)
            current = _json.loads(reg.read_text() or "[]")
            kept = [p for p in current if Path(p).exists()]
            if kept != current:
                _write_path_list(reg, kept)     # never a torn file for a reader
        except Exception:
            pass
    cap, pol, defaulted = machine_budget()
    return {"stores": stores, "total_mb": round(total, 3),
            "forgotten": sorted(forgotten),
            "machine_budget_mb": round(cap / 1e6, 3) if cap else None,
            "machine_policy": pol, "machine_budget_defaulted": defaulted,
            "over_budget": bool(cap and total * 1e6 > cap)}


def machine_budget() -> tuple[float | None, str, bool]:
    """The machine-wide cap across ALL stores (set at install by default, or
    by the owner: `config machine_budget_mb <MB> --shared`; policy likewise).
    Read via a read-only peek so any store can check it without opening the
    shared tier for writing. Returns (cap_bytes|None, policy, defaulted) —
    `defaulted` means the install default has not been reviewed yet."""
    import sqlite3
    from .db import shared_db_path
    p = shared_db_path()
    if not p.exists():
        return None, DEFAULT_POLICY, False
    try:
        refuse_emptied(p)
        ro = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        rows = dict(ro.execute(
            "SELECT key, value FROM meta WHERE key IN ('machine_budget_mb', "
            "'machine_budget_policy', 'machine_budget_defaulted')"))
        ro.close()
    except Exception:
        return None, DEFAULT_POLICY, False
    try:
        mb = float(rows.get("machine_budget_mb", ""))
    except ValueError:
        mb = 0
    pol = rows.get("machine_budget_policy", DEFAULT_POLICY)
    return (mb * 1e6 if mb > 0 else None,
            pol if pol in POLICIES else DEFAULT_POLICY,
            "machine_budget_defaulted" in rows)


def _enforce_machine_cap(store: MemoryStore) -> None:
    """Hold the MACHINE-WIDE cap at write time. The writing store fixes what
    it can — compress itself, then (policy prune) forget its own least-salient
    memories toward its share of the overshoot. A store never deletes another
    AI's memories; if its own best effort can't bring the machine under the
    cap, the write is refused with the per-store breakdown so the owner can
    shrink the right store."""
    cap, pol, _ = machine_budget()
    if cap is None:
        return
    if machine_usage()["total_mb"] * 1e6 <= cap:
        return
    tier_down(store, force_pressure=True)
    _vacuum(store)
    total = _machine_total(store)
    if pol == "prune" and total > cap:
        # aim the MACHINE total at the usual anti-thrash headroom below the
        # cap; this store sheds the difference (its own memories only). Only
        # when that can work: a small store beside a large one would forget
        # everything it holds and the write would be refused all the same.
        # Owner rules (feedback) are never the price of another store's size.
        cands = [c for c in prune_candidates(store)
                 if c["_class"] < _KIND_CLASS["feedback"]]
        can_free = _content_share(store, cands) * max(
            store_bytes(store) - floor_bytes(), 0)
        if can_free > total - cap:
            _prune(store, max(store_bytes(store) - (total - cap * PRUNE_HEADROOM),
                              floor_bytes()), False, cands)
    if _machine_total(store) > cap:
        u = machine_usage()
        per = "; ".join(f"{s['label']} {s['mb']} MB" for s in u["stores"])
        raise DiskBudgetExceededError(
            f"all FornixDB stores together are at the machine-wide cap "
            f"({round(cap / 1e6, 3)} MB; current {u['total_mb']} MB: {per}) and "
            "this store cannot fix that alone. Raise machine_budget_mb "
            "(--shared), or shrink the larger stores (`budget shrink`).")


def _machine_total(store: MemoryStore) -> float:
    """All stores together, this one at the size it settles at."""
    db, _ = _store_files(store)
    mine = str(db.resolve())
    return sum(store_bytes(store) if e["path"] == mine else e["mb"] * 1e6
               for e in machine_usage()["stores"])


def _content_share(store: MemoryStore, cands: list[dict]) -> float:
    """The part of this store's text that `cands` hold, 0 to 1."""
    total = store.conn.execute(
        "SELECT COALESCE(SUM(length(gist) + length(COALESCE(detail, ''))), 0) "
        "FROM memory").fetchone()[0]
    return sum(map(_text_len, cands)) / total if total else 0.0


def _text_len(row) -> int:
    return len(row["gist"] or "") + len(row["detail"] or "")


def make_room(store: MemoryStore) -> None:
    """Called before accepting a new memory. No budget or under budget: free.
    Over budget: tier-escalate, then apply the boundary policy — prune makes
    room for the newcomer; freeze refuses it (DiskBudgetExceededError).
    The per-store cap is checked first, then the machine-wide cap."""
    b = budget_bytes(store)
    if b is not None and store_bytes(store) > b:
        result = enforce(store)
        if (result["pruned"] or {}).get("refused"):
            raise DiskBudgetExceededError(
                f"disk_budget_mb ({result['budget_mb']} MB) is {result['pruned']['refused']}: "
                "nothing was deleted, and no new memory can be accepted. Raise it.")
        if result["over_after"] and policy(store) == "freeze":
            raise DiskBudgetExceededError(
                f"store is at its disk budget ({result['budget_mb']} MB) with policy "
                "'freeze' — not accepting new memories. Raise disk_budget_mb, or set "
                "budget_policy to 'prune' to forget low-salience memories instead.")
    _enforce_machine_cap(store)


def enforce(store: MemoryStore, dry_run: bool = False) -> dict:
    """One enforcement pass: tier escalation → vacuum → boundary policy."""
    b = budget_bytes(store)
    fp = footprint_bytes(store)
    out = {"budget_mb": round(b / 1e6, 3) if b else None,
           "policy": policy(store),
           "before_mb": round(fp["total"] / 1e6, 3),
           "tiered": None, "pruned": None, "dry_run": dry_run}
    if b is None or store_bytes(store) <= b:
        out["over_after"] = False
        return out

    # 1) compress before any forgetting
    out["tiered"] = tier_down(store, dry_run=dry_run, force_pressure=True)
    if not dry_run:
        _vacuum(store)

    # 2) boundary policy
    if store_bytes(store) > b and policy(store) == "prune":
        out["pruned"] = _prune(store, b * PRUNE_HEADROOM, dry_run)

    total = store_bytes(store)
    out["after_mb"] = round(total / 1e6, 3)
    out["over_after"] = total > b
    return out


def shrink(store: MemoryStore, target_mb: float, dry_run: bool = False) -> dict:
    """One-shot shrink-to-target — the owner's "reduce this space to X MB"
    (FornixDB #164). Distinct from the standing cap: runs once against the
    named target and leaves `disk_budget_mb` and `budget_policy` untouched.
    The command itself is the owner's explicit consent to true deletion (the
    same consent `budget_policy prune` encodes), so the policy setting is not
    consulted: tier escalation first (compress before any forgetting), then
    prune straight to the target — no headroom, the target IS the ask — then
    vacuum. A target below what an empty store takes is refused with nothing
    deleted: `reached` is False and `pruned.refused` says why."""
    target = float(target_mb) * 1e6
    if target <= 0:
        raise ValueError("shrink target must be a positive number of MB")
    store._check_writable()  # a frozen store refuses content mutation
    fp = store_bytes(store)
    out = {"target_mb": round(target / 1e6, 3),
           "before_mb": round(fp / 1e6, 3),
           "tiered": None, "pruned": None, "dry_run": dry_run}
    if fp <= target:
        out.update(after_mb=out["before_mb"], reached=True)
        return out

    if target > floor_bytes():
        out["tiered"] = tier_down(store, dry_run=dry_run, force_pressure=True)
        if not dry_run:
            _vacuum(store)
    if store_bytes(store) > target:
        out["pruned"] = _prune(store, target, dry_run)

    total = store_bytes(store)
    out["after_mb"] = round(total / 1e6, 3)
    out["reached"] = total <= target if not dry_run else None
    return out


def prune_candidates(store: MemoryStore) -> list[dict]:
    """All memories in forget-first order. Tombstoned rows go before any live
    memory; feedback goes last of all (within class: lowest effective salience,
    then oldest)."""
    rows = [dict(r) for r in store.conn.execute("SELECT * FROM memory")]
    for r in rows:
        r["_class"] = (0 if r["superseded_time"]
                       else _KIND_CLASS.get(r["kind"], 2))
        r["_eff"] = store.effective_salience(r)
    rows.sort(key=lambda r: (r["_class"], r["_eff"], r["event_time"] or ""))
    return rows


def _prune(store: MemoryStore, target_bytes: float, dry_run: bool,
           cands: list[dict] | None = None) -> dict:
    """Forget candidates until the store fits `target_bytes`. Stops early, and
    says why in `stopped`, when deleting does not do what it should: the store
    is in use by a reader (so nothing can be reclaimed yet), batches free
    nothing, or three times the text that had to go is already gone."""
    if target_bytes < floor_bytes():
        return {"candidates": 0, "first": [], "deleted": 0, "ids": [], "exhausted": False,
                "refused": f"less than the {round(floor_bytes() / 1e6, 2)} MB an "
                           "empty store takes"}
    if cands is None:
        cands = prune_candidates(store)
    if dry_run:
        return {"candidates": len(cands),
                "first": [c["id"] for c in cands[:10]], "deleted": 0}
    deleted: list[int] = []
    size, stopped, idle, gone = store_bytes(store), None, 0, 0
    enough = 3 * (size - target_bytes)
    while cands and size > target_bytes and not stopped:
        gone += sum(map(_text_len, cands[:PRUNE_BATCH]))
        batch = [c["id"] for c in cands[:PRUNE_BATCH]]
        cands = cands[PRUNE_BATCH:]
        ph = ",".join("?" * len(batch))
        # one transaction per batch: the archive-path lookup and the deletes
        # see one consistent state (VACUUM stays outside — it can't run in a
        # transaction)
        with store.write_txn() as conn:
            # cold-archive files that hold detail for rows about to go away
            arc_paths = {r["location"] for r in conn.execute(
                f"SELECT location FROM detail_archive WHERE memory_id IN ({ph}) "
                "AND location IS NOT NULL", batch)}
            conn.execute(
                f"UPDATE memory SET superseded_by = NULL WHERE superseded_by IN ({ph})",
                batch)
            conn.execute(f"DELETE FROM memory WHERE id IN ({ph})", batch)
        deleted += batch
        for path in arc_paths:
            _compact_archive(store, cold_file(path, _store_files(store)[0]))
        clear = _vacuum(store)
        was, size = size, store_bytes(store)
        idle = idle + 1 if size >= was else 0
        if size <= target_bytes:
            break
        if not clear:
            stopped = "another program is reading the store; try again when it is done"
        elif idle >= 3:
            stopped = "deleting memories freed no space"
        elif gone > enough:
            stopped = "deleted three times the text that had to go"
    return {"deleted": len(deleted), "ids": deleted,
            "exhausted": not cands and size > target_bytes,
            **({"stopped": stopped} if stopped else {})}


def _compact_archive(store: MemoryStore, path: Path) -> None:
    """Rewrite one cold-archive file keeping only entries whose memory still
    exists — pruning must reclaim archive bytes too."""
    if not path.exists():
        return
    keep = []
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            mid = json.loads(line)["memory_id"]
            if store.conn.execute("SELECT 1 FROM memory WHERE id = ?",
                                  (mid,)).fetchone():
                keep.append(line)
    if keep:
        # a new file, then a rename: a crash halfway must not cost the other
        # memories in this month's file their only copy
        tmp = path.with_name(path.name + ".part")
        with open(tmp, "wb") as raw:
            with gzip.open(raw, "wt", encoding="utf-8") as fh:
                fh.writelines(keep)
            raw.flush()
            os.fsync(raw.fileno())
        _restrict_to_owner_path(tmp)
        os.replace(tmp, path)
    else:
        path.unlink()


def _vacuum(store: MemoryStore) -> bool:
    """Reclaim free pages and fold the write-ahead log back. False when another
    connection is still reading, so the log could not be emptied."""
    store.conn.commit()
    # deleted rows stay in the search index until it is merged; measured before
    # that, a prune sees little freed and goes on deleting
    with store.write_txn() as conn:
        conn.execute("INSERT INTO memory_fts(memory_fts) VALUES('optimize')")
    store.conn.execute("VACUUM")
    return not store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
