"""P3b retention tiers (Design §13.2) — mechanical, judgment-free, reversible.

hot          full detail in the memory row
consolidated detail zlib-compressed into detail_archive (row.detail = NULL)
cold         detail appended to <store>/<db-stem>.archive/YYYY-MM.jsonl.gz; pointer kept
             (per-store dir so stores sharing a directory never share a file)

Nothing is ever deleted (owner decision 2026-06-11): show() transparently
restores detail from either tier. Tier-down applies only to episodic rows at
the default thresholds; under disk pressure (max_store_mb config) thresholds
escalate and semantic/reference join — feedback never tiers down.
"""

from __future__ import annotations

import gzip
import json
import os
import zlib
from datetime import datetime
from pathlib import Path

from . import clock
from .core import MemoryStore
from .db import _restrict_to_owner_path
from .multistore import get_config

# (tier, max_eff_salience, min_age_days) — episodic defaults
CONSOLIDATE_BELOW, CONSOLIDATE_AGE = 0.15, 60
COLD_BELOW, COLD_AGE = 0.08, 180

_SCHEMA = """
CREATE TABLE IF NOT EXISTS detail_archive (
    memory_id   INTEGER PRIMARY KEY REFERENCES memory(id) ON DELETE CASCADE,
    compression TEXT NOT NULL,           -- 'zlib' | 'jsonl-gz'
    data        BLOB,                    -- zlib-compressed detail (consolidated)
    location    TEXT                     -- archive file path (cold)
);
"""


def _has_archive(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                        "AND name = 'detail_archive'").fetchone() is not None


def _ensure(store: MemoryStore) -> None:
    # one plain statement, and only when it is missing: executescript would
    # commit the transaction a tier pass is in the middle of
    if not _has_archive(store.conn):
        store.conn.execute(_SCHEMA)
        store.conn.commit()


def _db_path(store: MemoryStore) -> Path:
    return Path(store.conn.execute("PRAGMA database_list").fetchone()[2])


def _db_dir(store: MemoryStore) -> Path:
    return _db_path(store).parent


def archive_dir_for(db_path: str | Path) -> Path:
    """Cold-archive dir for a store, keyed to the db FILENAME, not just its
    directory — the single source of truth (budget.py footprint/prune use it too).

    Multiple stores often share one directory — e.g. different AIs keeping
    ~/.fornixdb/fornix.db and ~/.fornixdb/artist.db. A shared `archive/` dir
    would put both stores' cold rows in the same YYYY-MM.jsonl.gz, and since
    memory_id is per-store autoincrement, ids collide and load_detail could
    return another store's detail. A per-store `<stem>.archive/` keeps each
    store's archive entirely its own."""
    p = Path(db_path)
    return p.parent / f"{p.stem}.archive"


def _archive_dir(store: MemoryStore) -> Path:
    return archive_dir_for(_db_path(store))


def cold_file(location: str, db_path: str | Path, beside_only: bool = False) -> Path:
    """Where a cold-archive file is now. The row holds the path it was written
    to; a store that was moved, renamed or copied has the file beside it.
    `beside_only` is for a store file somebody handed over: a path written in
    it is not a reason to open that file here."""
    name = location.replace("\\", "/").rsplit("/", 1)[-1]     # written on any system
    from .db import both_places
    beside = [archive_dir_for(p) / name for p in both_places(db_path)]
    here = next((f for f in beside if f.is_file()), beside[0])
    return here if beside_only or here.is_file() else Path(location)


class DetailReader:
    """Reads tiered detail back for a store open as `conn` whose file is
    `db_path`. Each cold file is read once, so a whole store can be copied."""

    def __init__(self, conn, db_path: str | Path, beside_only: bool = False):
        self.conn, self.db_path, self.beside_only = conn, db_path, beside_only
        self.has = _has_archive(conn)
        self._files: dict[str, dict] = {}

    def get(self, memory_id: int) -> str | None:
        """The archived detail, or None when there is none or its file is gone."""
        if not self.has:
            return None
        row = self.conn.execute(
            "SELECT compression, data, location FROM detail_archive "
            "WHERE memory_id = ?", (memory_id,)).fetchone()
        if row is None:
            return None
        if row[0] == "zlib":
            return zlib.decompress(row[1]).decode("utf-8")
        if row[2] not in self._files:
            self._files[row[2]] = _read_cold(
                cold_file(row[2], self.db_path, self.beside_only))
        return self._files[row[2]].get(memory_id)


def _read_cold(path: Path) -> dict:
    """{memory id: detail} of one cold file; the last entry for an id counts."""
    out: dict = {}
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            for line in fh:
                d = json.loads(line)
                out[d["memory_id"]] = d["detail"]
    except (OSError, EOFError, ValueError, KeyError, zlib.error):
        pass                      # gone or damaged: what could be read counts
    return out


def load_detail(store: MemoryStore, mem: dict) -> str | None:
    """Restore detail for a tiered row — the 'give me a second' fetch. None
    when the archive file is missing: the gist still answers."""
    return DetailReader(store.conn, _db_path(store)).get(mem["id"])


def fold_cold(conn, src_path: str | Path, beside_only: bool = False) -> int:
    """Bring cold detail into `conn`, a COPY of the store at `src_path`, so the
    copy is complete in one file. Returns how many rows' archive was missing."""
    if not _has_archive(conn):
        return 0
    reader, missing = DetailReader(conn, src_path, beside_only), 0
    for (mid,) in conn.execute("SELECT memory_id FROM detail_archive "
                               "WHERE location IS NOT NULL").fetchall():
        detail = reader.get(mid)
        if detail is None:
            missing += 1
            continue
        conn.execute("UPDATE detail_archive SET compression = 'zlib', data = ?, "
                     "location = NULL WHERE memory_id = ?",
                     (zlib.compress(detail.encode("utf-8"), 9), mid))
        conn.execute("UPDATE memory SET retention_tier = 'consolidated' WHERE id = ?", (mid,))
    conn.commit()
    return missing


def _consolidate_row(store: MemoryStore, row) -> None:
    store.conn.execute(
        "INSERT OR REPLACE INTO detail_archive(memory_id, compression, data, location) "
        "VALUES (?,?,?,NULL)",
        (row["id"], "zlib", zlib.compress(row["detail"].encode("utf-8"), 9)))
    store.conn.execute(
        "UPDATE memory SET detail = NULL, retention_tier = 'consolidated' WHERE id = ?",
        (row["id"],))


def _cold_row(store: MemoryStore, row) -> None:
    detail = row["detail"]
    if detail is not None and row["retention_tier"] != "hot":
        return      # its archived half could not be read (_rejoin): write over nothing
    if detail is None:  # consolidated → cold: pull from zlib first
        detail = load_detail(store, dict(row))
        if detail is None:
            return              # nothing readable to move: leave the row as it is
    arc_dir = _archive_dir(store)
    new_dir = not arc_dir.exists()
    arc_dir.mkdir(parents=True, exist_ok=True)
    if new_dir:
        _restrict_to_owner_path(arc_dir, is_dir=True)
    month = (row["event_time"] or "0000-00")[:7]
    path = arc_dir / f"{month}.jsonl.gz"
    new_file = not path.exists()
    with open(path, "ab") as raw:
        with gzip.open(raw, "at", encoding="utf-8") as fh:
            fh.write(json.dumps({"memory_id": row["id"], "gist": row["gist"],
                                 "detail": detail, "archived": clock.now().isoformat()})
                     + "\n")
        raw.flush()
        os.fsync(raw.fileno())      # on disk before the database lets go of it
    if new_file:  # cold archives hold detail — same personal-data class as the db
        _restrict_to_owner_path(path)
    store.conn.execute(
        "INSERT OR REPLACE INTO detail_archive(memory_id, compression, data, location) "
        "VALUES (?,?,NULL,?)", (row["id"], "jsonl-gz", str(path)))
    store.conn.execute(
        "UPDATE memory SET detail = NULL, retention_tier = 'cold' WHERE id = ?",
        (row["id"],))


def _rejoin(store: MemoryStore) -> None:
    """Rows with a detail of their own AND an archived one: gist-backfill used to
    put a long gist's overflow in front of nothing while the real detail sat in
    the archive, and the next move wrote over it. Put the two together."""
    for r in store.conn.execute(
            "SELECT m.id, m.detail FROM memory m JOIN detail_archive a "
            "ON a.memory_id = m.id WHERE m.detail IS NOT NULL").fetchall():
        archived = load_detail(store, {"id": r["id"]})
        if archived is None:
            continue            # out of reach now: _cold_row leaves the row alone
        whole = r["detail"] if archived in r["detail"] else \
            f"{r['detail']}\n\n{archived}".strip()
        store.conn.execute("UPDATE memory SET detail = ?, retention_tier = 'hot' "
                           "WHERE id = ?", (whole, r["id"]))
        store.conn.execute("DELETE FROM detail_archive WHERE memory_id = ?", (r["id"],))


def _under_pressure(store: MemoryStore) -> bool:
    budget = get_config(store, "max_store_mb")
    if budget:
        db_path = Path(store.conn.execute("PRAGMA database_list").fetchone()[2])
        if db_path.stat().st_size / 1e6 > float(budget):
            return True
    # the hard total-footprint cap (§13.2) is also disk pressure
    from .budget import budget_bytes, store_bytes
    b = budget_bytes(store)
    return b is not None and store_bytes(store) > b


def tier_down(store: MemoryStore, dry_run: bool = False,
              force_pressure: bool = False) -> dict:
    """One mechanical pass. Returns counts; with dry_run, only counts.
    force_pressure: budget enforcement (§13.2) escalates thresholds directly."""
    _ensure(store)
    pressure = force_pressure or _under_pressure(store)
    kinds = ("episodic", "semantic", "reference") if pressure else ("episodic",)
    c_below, c_age = (CONSOLIDATE_BELOW * 2, CONSOLIDATE_AGE / 2) if pressure \
        else (CONSOLIDATE_BELOW, CONSOLIDATE_AGE)
    k_below, k_age = (COLD_BELOW * 2, COLD_AGE / 2) if pressure \
        else (COLD_BELOW, COLD_AGE)

    now = clock.now()
    moved = {"consolidated": 0, "cold": 0, "pressure": pressure}
    ph = ",".join("?" * len(kinds))

    def _pass(conn) -> None:
        rows = conn.execute(
            f"SELECT * FROM memory WHERE kind IN ({ph}) AND detail IS NOT NULL "
            "AND retention_tier IN ('hot','consolidated')", list(kinds)).fetchall()
        # cold candidates include already-consolidated rows (detail is NULL there)
        rows += conn.execute(
            f"SELECT * FROM memory WHERE kind IN ({ph}) AND retention_tier = 'consolidated' "
            "AND detail IS NULL", list(kinds)).fetchall()
        for row in rows:
            try:
                age = (now - datetime.fromisoformat(row["event_time"])).days
            except (ValueError, TypeError):
                continue
            eff = store.effective_salience(dict(row), now)
            if row["retention_tier"] != "cold" and eff < k_below and age > k_age:
                if not dry_run:
                    _cold_row(store, row)
                moved["cold"] += 1
            elif (row["retention_tier"] == "hot" and row["detail"]
                  and eff < c_below and age > c_age):
                if not dry_run:
                    _consolidate_row(store, row)
                moved["consolidated"] += 1

    if dry_run:
        _pass(store.conn)
    else:
        # one transaction around select + moves: a second pass racing this one
        # waits on the lock, then re-selects and skips the rows already tiered
        # (instead of archiving the same detail twice)
        with store.write_txn() as conn:
            _rejoin(store)
            _pass(conn)
    return moved


def tier_status(store: MemoryStore) -> dict:
    _ensure(store)
    return {r["retention_tier"]: r["c"] for r in store.conn.execute(
        "SELECT retention_tier, count(*) c FROM memory GROUP BY retention_tier")}
