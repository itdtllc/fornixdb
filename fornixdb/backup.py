"""Online backups of a store and its companions (shared tier, server credentials).

Uses SQLite's backup API, so it is safe while a server or hooks are writing:
the copy is a consistent snapshot, never a torn file, and it holds archived
detail too (a store keeps old detail in files beside it). Each copy is checked with
`PRAGMA integrity_check` before it replaces anything, written owner-only, and
older copies of the same file beyond `keep` are removed.

Backups are plain SQLite files, exactly as sensitive as the store itself. Keep
the backup folder on an encrypted disk (FileVault, BitLocker, LUKS), and encrypt
any copy that leaves the machine.

Restore is a file copy with the server stopped: put the backup back at the
store's path (and auth.db beside it, if you backed that up), then start again.
`verify()` reports what a backup holds before you trust it.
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
    from .db import _restrict_to_owner_path
    from .tiers import fold_cold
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
    path = Path(path).expanduser()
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
