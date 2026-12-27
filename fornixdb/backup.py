"""Online backups of a store and its companions (shared tier, server credentials).

Uses SQLite's backup API, so it is safe while a server or hooks are writing:
the copy is a consistent snapshot, never a torn file, and it holds archived
detail too (a store keeps old detail in files beside it). Each copy is checked with
`PRAGMA integrity_check` before it replaces anything, written owner-only, and
older copies of the same file beyond `keep` are removed.

Backups are plain SQLite files, exactly as sensitive as the store itself. Keep
the backup folder on an encrypted disk (FileVault, BitLocker, LUKS), and encrypt
any copy that leaves the machine.

`put_back()` restores a store from a copy. Never copy the file over by hand: a
`-wal` file left beside the old store is read into the new one and damages it.
`verify()` reports what a backup holds before you trust it. With a server, stop
it first. Its auth.db is not a store: with the server stopped, move the old one
away with its -wal and -shm, then copy the backup to its place.
"""

from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path

_STAMP = "%Y%m%d-%H%M%S"
_NAME = re.compile(r"^(?P<stem>.+)-(?P<ts>\d{8}-\d{6})\.db$")


def _ro_uri(path: Path) -> str:
    return path.resolve().as_uri() + "?mode=ro"


def _copy(src: Path, dest: Path) -> int:
    """Copy one database. Detail that a store keeps in archive files beside it
    is folded into the copy, so one file restores everything. Returns how many
    memories' archive file was missing."""
    from .db import _restrict_to_owner_path, refuse_emptied
    from .tiers import fold_cold
    refuse_emptied(src)
    tmp = dest.with_name(dest.name + ".part")
    if tmp.exists():
        tmp.unlink()
    s = sqlite3.connect(_ro_uri(src), uri=True, timeout=30)
    try:
        d = sqlite3.connect(str(tmp))
        try:
            s.backup(d)
            missing = fold_cold(d, src)
            ok = d.execute("PRAGMA integrity_check").fetchone()[0]
            if ok != "ok":
                raise RuntimeError(f"backup of {src.name} failed its integrity check: {ok}")
            d.execute("PRAGMA journal_mode=DELETE")   # one self-contained file
        finally:
            d.close()
    finally:
        s.close()
    _restrict_to_owner_path(tmp)
    os.replace(tmp, dest)
    return missing


def _prune(dest_dir: Path, stem: str, keep: int) -> list[Path]:
    mine = sorted((p for p in dest_dir.iterdir()
                   if (m := _NAME.match(p.name)) and m["stem"] == stem),
                  key=lambda p: p.name)
    gone = mine[:-keep] if keep > 0 else []
    for p in gone:
        p.unlink()
    return gone


def backup(sources: list[Path], dest_dir: Path, *, keep: int = 14,
           now: datetime | None = None) -> dict:
    """Copy each existing source into dest_dir as <stem>-<stamp>.db.
    Returns {"written": [paths], "pruned": [paths], "skipped": [paths],
    "missing": {path: memories whose archived detail could not be found}}."""
    from .db import _restrict_to_owner_path
    dest_dir = Path(dest_dir).expanduser()
    if not dest_dir.exists():
        dest_dir.mkdir(parents=True, mode=0o700)
        _restrict_to_owner_path(dest_dir, is_dir=True)
    stamp = (now or datetime.now()).strftime(_STAMP)
    out = {"written": [], "pruned": [], "skipped": [], "missing": {}}
    seen: set[str] = set()
    for src in sources:
        src = Path(src).expanduser()
        if not src.is_file():
            out["skipped"].append(src)
            continue
        stem = src.stem
        if stem in seen:                      # two sources named alike: keep both
            stem = f"{src.parent.name}-{stem}"
        seen.add(stem)
        dest = dest_dir / f"{stem}-{stamp}.db"
        if missing := _copy(src, dest):
            out["missing"][dest] = missing
        out["written"].append(dest)
        out["pruned"].extend(_prune(dest_dir, stem, keep))
    return out


def verify(path: Path) -> dict:
    """What a backup holds: integrity, and row counts for the tables a person
    would check before restoring (memories, live ones, clients)."""
    from .db import refuse_emptied
    path = Path(path).expanduser()
    refuse_emptied(path)
    c = sqlite3.connect(_ro_uri(path), uri=True)
    try:
        info = {"path": str(path), "integrity": c.execute(
            "PRAGMA integrity_check").fetchone()[0]}
        tables = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "memory" in tables:
            info["memories"] = c.execute("SELECT COUNT(*) FROM memory").fetchone()[0]
            cols = {r[1] for r in c.execute("PRAGMA table_info(memory)")}
            if "superseded_by" in cols:
                info["current"] = c.execute(
                    "SELECT COUNT(*) FROM memory WHERE superseded_by IS NULL").fetchone()[0]
            info["newest"] = c.execute(
                "SELECT MAX(recorded_time) FROM memory").fetchone()[0] \
                if "recorded_time" in cols else None
        if "client" in tables:
            info["clients"] = c.execute("SELECT COUNT(*) FROM client").fetchone()[0]
        return info
    finally:
        c.close()


class PutBackRefused(RuntimeError):
    """Nothing was changed; the message says why."""


def _in_use(db: Path) -> bool:
    """Is a healthy store open somewhere else? Every connection to a store in
    WAL mode, idle or not, keeps the journal mode from changing. A damaged one
    is not asked: SQLite would clear away its -wal, which can hold the newest
    memories."""
    from .db import _is_damaged
    if _is_damaged(db):
        return False
    try:
        c = sqlite3.connect(db.resolve().as_uri() + "?mode=rw", uri=True, timeout=0.5)
    except sqlite3.Error:
        return False
    try:
        c.execute("PRAGMA journal_mode = DELETE").fetchone()
        return False
    except sqlite3.DatabaseError as e:
        return "locked" in str(e).lower()
    finally:
        c.close()


def put_back(copy: Path, db: Path, *, now: datetime | None = None) -> dict:
    """Make `copy` the store at `db`. The files that are there now are moved
    aside, never deleted: the store with its -wal and -shm, which must not stay
    beside the copy. Raises PutBackRefused before anything is changed; when the
    last step fails, the old files are moved back.
    Returns {"aside": [paths], "memories": n, "missing": memories whose archived
    detail the backup does not hold}."""
    from .db import both_places
    copy, db = Path(copy).expanduser(), Path(db).expanduser()
    places = both_places(db)
    db = places[-1]                         # behind a link: the real file is replaced
    if not copy.is_file():
        raise PutBackRefused(f"no file at {copy}")
    if db.exists() and copy.resolve() == db.resolve():
        raise PutBackRefused(f"{copy} is the store itself, not a copy of it")
    try:
        info = verify(copy)
    except sqlite3.DatabaseError as e:
        raise PutBackRefused(f"{copy} cannot be used as a backup: {e}") from e
    if info["integrity"] != "ok":
        raise PutBackRefused(f"{copy} is damaged itself: {info['integrity'][:200]}")
    if "memories" not in info:
        raise PutBackRefused(f"{copy} holds no memories: it is not the backup of a store")
    if db.is_file() and _in_use(db):
        raise PutBackRefused(f"{db} is open in another program. Close every AI app and "
                             "session that uses it (and stop the server), then try again")
    db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = (now or datetime.now()).strftime(_STAMP)
    new = db.with_name(f"{db.name}.new-{stamp}")
    part = new.with_name(new.name + ".part")
    if new.exists() or part.exists():
        raise PutBackRefused(f"{new} is there already; try again")
    try:
        missing = _copy(copy, new)          # checked again, owner-only
    except (OSError, RuntimeError, sqlite3.Error) as e:     # such as a full disk
        for f in (new, part):
            f.unlink(missing_ok=True)
        raise PutBackRefused(f"the backup could not be copied to {db.parent}: {e}") from e
    moved: list[tuple[Path, Path]] = []
    try:
        for f, end in [(db, "")] + [(p.with_name(p.name + end), end)
                                    for p in places for end in ("-wal", "-shm")]:
            if f.exists():
                to = f.with_name(f"{f.name.removesuffix(end)}.aside-{stamp}{end}")
                if to.exists():
                    raise FileExistsError(17, "is there already; try again", str(to))
                os.replace(f, to)
                moved.append((f, to))
        os.replace(new, db)
    except OSError as e:
        for f, to in reversed(moved):
            os.replace(to, f)
        new.unlink(missing_ok=True)
        raise PutBackRefused(f"{e.filename}: {e.strerror}. Everything is as it was. Is the "
                             "store open in another program?") from e
    return {"aside": [to for _, to in moved], "memories": info["memories"], "missing": missing}
