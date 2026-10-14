"""Follow a host AI's native file-memory — additive, never a takeover (§15.2 #2).

Owner directive 2026-06-16: FornixDB must NEVER short-circuit a host AI's own
memory mechanism. For a consumer that HAS native memory (e.g. Claude Code, whose
memory Anthropic controls and may improve), the flow is **native → FornixDB**:
FornixDB *follows* the native memory directory downstream via this adapter,
adding what native can't do (time/episodic axis, ranked recall, supersede
history) — it never owns the directory, generates those files, or sits in the
write path. The native mechanism stays authoritative, evolvable, and removable;
delete FornixDB and native memory is untouched.

Mode control — the user chooses and is always shown what runs (`ingest_mode`):
  explicit  no background automation at all (native ingest AND passive session
            capture suppressed); FornixDB is used only via deliberate tool/CLI
            calls. The user's "leave my background alone" switch.
  passive   (default) background automation runs: native auto-ingest on the
            session hook + passive session capture. Native ingest additionally
            requires a configured `native_dir`, so it is still opt-in.
  both      background automation runs AND the AI is encouraged to also capture/
            recall explicitly.
"""

from __future__ import annotations

from ..core import MemoryStore
from ..multistore import get_config, set_config

MODES = ("explicit", "passive", "both")
SOURCE = "claude-code-native"


def ingest_mode(store: MemoryStore) -> str:
    m = (get_config(store, "ingest_mode", "passive") or "passive").lower()
    return m if m in MODES else "passive"


def set_ingest_mode(store: MemoryStore, mode: str) -> str:
    mode = mode.lower()
    if mode not in MODES:
        return f"mode must be one of {', '.join(MODES)}"
    set_config(store, "ingest_mode", mode)
    return f"ingest_mode = {mode}"


def auto_background_enabled(store: MemoryStore) -> bool:
    """True when background automation may run (passive/both); False in explicit
    mode. The session hook checks this before capturing OR ingesting."""
    return ingest_mode(store) in ("passive", "both")


def native_dir(store: MemoryStore) -> str | None:
    return get_config(store, "native_dir", None)


def set_native_dir(store: MemoryStore, path: str) -> str:
    set_config(store, "native_dir", path)
    return f"native_dir = {path}"


def _memory_dirs(directory: Path) -> list[Path]:
    """The memory directories under `directory`: itself when it holds memory
    files, else every `<project>/memory` beneath it — so `native_dir` may name
    one project's memory home OR the host's whole projects root. A host that
    keeps one memory home per project (Claude Code does) otherwise has all but
    one of them silently unfollowed (2026-10-14: 1 home of 11 mirrored)."""
    if any(directory.glob("*.md")):
        return [directory]
    return sorted(d for d in directory.glob("*/memory")
                  if d.is_dir() and any(d.glob("*.md")))


def _project_for(store: MemoryStore, memory_dir: Path) -> str | None:
    """The project a memory home belongs to, read from the working directory
    its sessions recorded (the transcripts beside it), not from the encoded
    directory name — that name flattens every path separator to a dash, so
    `Widgets-Widgets` (a nested repo) and `Field-Notes` (a dash) cannot
    be told apart. Majority vote over a few sessions' first recorded cwd.

    A home whose transcripts have all aged out (the host prunes them) falls
    back to the directory name's last segment, but only when that is already a
    project this store knows — a guess at an unknown name stays unfiled."""
    import json
    from collections import Counter
    from ..proactive import active_project_from_cwd
    votes: Counter = Counter()
    sessions = sorted(memory_dir.parent.glob("*.jsonl"),
                      key=lambda p: p.stat().st_mtime, reverse=True)[:5]
    for path in sessions:
        try:
            with path.open(encoding="utf-8", errors="ignore") as fh:
                for i, line in enumerate(fh):
                    if i > 200:
                        break
                    try:
                        cwd = json.loads(line).get("cwd")
                    except (ValueError, AttributeError):
                        continue
                    if cwd:
                        name = active_project_from_cwd(cwd)
                        if name:
                            votes[name] += 1
                        break
        except OSError:
            continue
    if votes:
        return votes.most_common(1)[0][0]
    from ..context import known_project_for_cwd
    return known_project_for_cwd(store, memory_dir.parent.name.split("-")[-1])


def ingest(store: MemoryStore, path: str | None = None) -> dict:
    """Follow the native memory directory into this store: additive, idempotent
    (skips memories already present by name), with content-level dedup so the
    same fact re-slugged under a new name is not double-stored. Returns the
    import counts plus the directory used. Caller decides WHEN to run this
    (the session hook in passive/both mode, or an explicit `fornixdb ingest`).

    Each memory home's rows are filed under that home's project. Unfiled rows
    rank against every project's questions alike: measured 2026-10-14, a
    project's freshly imported memories displaced another project's answers in
    the ranking eval. Rows an earlier ingest left unfiled get their project
    filled in (only ever where none is set — never relabelled)."""
    directory = path or native_dir(store)
    if not directory:
        return {"ok": False, "reason": "no native_dir configured "
                "(`fornixdb ingest --dir <path>`)"}
    from pathlib import Path
    from .markdown_import import import_directory
    from ..core import _canonical_project
    total = {"imported": 0, "skipped": 0, "links": 0, "filed": 0, "homes": 0}
    for mdir in _memory_dirs(Path(directory).expanduser()):
        project = _project_for(store, mdir)
        r = import_directory(store, mdir, source=SOURCE, dedup_gist=True,
                             project=project)
        total["imported"] += r.get("imported", 0)
        total["skipped"] += r.get("skipped", 0)
        total["links"] += r.get("links", 0)
        total["homes"] += 1
        if project and not store.frozen():
            cur = store.conn.execute(
                "UPDATE memory SET project = ? WHERE source = ? "
                "AND project IS NULL AND source_ref LIKE ? ESCAPE '\\'",
                (_canonical_project(store, project), SOURCE,
                 _like_prefix(str(mdir)) + "%"))
            store.conn.commit()
            total["filed"] += cur.rowcount
    total.update({"ok": True, "dir": str(directory)})
    return total


def _like_prefix(path: str) -> str:
    """`path` + separator, escaped for a LIKE prefix match (a directory name
    may carry `_` or `%`, which LIKE would read as wildcards)."""
    import os
    def esc(t: str) -> str:
        return t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return esc(path.rstrip("/\\") + os.sep)
