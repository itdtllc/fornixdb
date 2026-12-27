"""Active-project / context detection for project-scoped pulse recall.

A "context" is a label the user works under (e.g. "fornixdb"). A memory belongs
to it if its project field OR any of its (non-structural) topics matches the
label or one of the label's aliases — the belongs test itself is set logic in
`core.effective_floor`. This module owns everything around it that needs config
or the store's vocabulary, and is host-neutral (pure Python + the store):

  - **Aliases** (`config project_aliases`): so fornixdb == engramdb == aimemory,
    bridging a project's messy historical names. The FIRST label in a group is
    that project's canonical spelling.
  - **Canonical labels** (`canonical_project`): one project, one stored spelling.
    Labels equal under case-folding are the same project — the store's own
    dominant spelling wins — and an alias group overrides that. Applied on the
    way IN (so capture can't fragment a project by cwd casing) and to the label
    a caller filters by (so a query still finds rows written before the fold).
  - **Declarable labels**: the project values + alias labels a user could *name*
    when they say what they're working on. (Topics aren't declarable — many are
    structural like "reference"/"milestone" — but they DO count in the belongs
    test.)
  - **Prompt detection**: a cue phrase ("continue the X project", "working on X",
    "switch to X") naming a declarable label sets the SESSION's active context,
    sticky until the user declares a different one. Conservative on purpose — a
    passing mention mid-task must not flip context.

Precedence for the active context (resolved in `proactive.resolve_active_project`):
a pinned `config active_project` > this session's prompt-declared label > the
host-supplied cwd basename > none.
"""

from __future__ import annotations

import re

from .multistore import get_config, set_config

_SESSION_KEY = "active_project_session_"   # + session_id

# "I am declaring what I'm working on" cues. Tight by design: a bare mention of a
# project name without one of these does NOT change the active context.
_CUE = re.compile(
    r"\b(?:work(?:ing)?\s+(?:on|with)|continue|resume|switch(?:ing)?\s+to|"
    r"let'?s\s+(?:do|continue|work\s+on|pick\s+up)|pick\s+up|back\s+to|"
    r"start(?:ing)?\s+(?:on|with))\b",
    re.I)


def _norm(s: str | None) -> str:
    return (s or "").strip().lower()


def ordered_alias_groups(store) -> list[list[str]]:
    """`config project_aliases` as ordered groups, ORIGINAL casing kept. Format:
    groups separated by ';' or newlines; labels within a group by '=' or ','.
    e.g. "fornixdb=engramdb,aimemory; studio=archive".

    Whitespace separates nothing — it is part of the label, because project names
    have spaces in them ("Site Notes"). Splitting on it silently tore that
    group's third member into two junk labels, so the real one never aliased.

    Order carries meaning: the first label is the group's canonical spelling, and
    it is the one `canonical_project` rewrites the others to. Duplicates within a
    group are dropped, first occurrence winning."""
    raw = get_config(store, "project_aliases", "") or ""
    groups: list[list[str]] = []
    for chunk in re.split(r"[;\n]+", raw):
        labels: list[str] = []
        seen: set[str] = set()
        for x in re.split(r"[=,]+", chunk):
            lab = x.strip()
            if lab and _norm(lab) not in seen:
                seen.add(_norm(lab))
                labels.append(lab)
        if len(labels) > 1:
            groups.append(labels)
    return groups


def alias_groups(store) -> list[set[str]]:
    """`ordered_alias_groups` as case-folded sets — the membership view used by
    the belongs test, where order and casing are irrelevant."""
    return [{_norm(x) for x in g} for g in ordered_alias_groups(store)]


def aliases_for(store, label: str) -> set[str]:
    """Every label equivalent to `label` (its alias group), EXCLUDING `label`
    itself. Empty when it has no aliases."""
    l = _norm(label)
    out: set[str] = set()
    for g in alias_groups(store):
        if l in g:
            out |= g
    out.discard(l)
    return out


def _stored_label_counts(store) -> list[tuple[str, int]]:
    """Every distinct non-empty project spelling in the store with its row count,
    ordered most-used first (ties broken alphabetically so the result is stable)."""
    try:
        rows = store.conn.execute(
            "SELECT project, COUNT(*) FROM memory "
            "WHERE project IS NOT NULL AND project <> '' "
            "GROUP BY project").fetchall()
    except Exception:
        return []
    return sorted(((p, n) for p, n in rows), key=lambda r: (-r[1], r[0]))


def project_canon_map(store) -> dict[str, str]:
    """Folded label -> the canonical spelling that label should be written as.

    Two sources, config winning: an alias group's FIRST label canonicalizes every
    other member of the group, and otherwise a project's dominant spelling in the
    store canonicalizes its own case variants. Only case-folding and owner-declared
    aliases merge anything — two genuinely different names never collapse on their
    own, because deciding they mean one project is the owner's call, not ours."""
    out: dict[str, str] = {}
    # Dominant stored spelling first, so config can overwrite it below.
    for label, _n in reversed(_stored_label_counts(store)):
        out[_norm(label)] = label.strip()
    for group in ordered_alias_groups(store):
        canon = group[0].strip()
        for member in group:
            out[_norm(member)] = canon
    return out


def canonical_project(store, label: str | None) -> str | None:
    """The spelling `label` should be stored and queried under. Unknown labels
    (a project's first memory) canonicalize to themselves, merely trimmed — a new
    project must not need config to be storable."""
    if label is None:
        return None
    lab = label.strip()
    if not lab:
        return lab
    return project_canon_map(store).get(_norm(lab), lab)


def project_equivalents(store, label: str | None) -> list[str]:
    """Every spelling PRESENT IN THIS STORE that means the same project as
    `label`, canonical first. This is what a project filter must match on: a store
    written before the fold — or a read-only peer that will never be rewritten —
    still holds the old spellings, and a query for one of them must find them all.
    Returns [label] when nothing else matches, so callers can filter unconditionally."""
    if label is None:
        return []
    lab = label.strip()
    if not lab:
        return [lab]
    canon = canonical_project(store, lab)
    cmap = project_canon_map(store)
    out = [canon]
    for stored, _n in _stored_label_counts(store):
        s = stored.strip()
        if cmap.get(_norm(s), s) == canon and s not in out:
            out.append(s)
    if lab not in out:          # the caller's own spelling, even if unstored
        out.append(lab)
    return out


def known_project_for_cwd(store, cwd: str | None = None) -> str | None:
    """The project a write from `cwd` (default: the process's) belongs to — but
    ONLY when the directory's name is already a project this store knows (a
    stored label or a declared alias). An agent's `store` call carries no
    project unless it remembers to pass one, and in practice it does not
    (2026-10-14: 32 episodic rows in two weeks, each naming its project in the
    prose and filed under none). Unknown names stay unfiled rather than minting
    a label from wherever the shell happens to be — that is how a store grows
    `scratchpad` and `edit` projects."""
    import os
    from pathlib import Path
    try:
        name = Path(cwd or os.getcwd()).name.strip()
    except OSError:
        return None
    if not name:
        return None
    return project_canon_map(store).get(_norm(name))


GOALS_FILE = "GOALS.md"


def goals_file(cwd: str | None = None) -> str | None:
    """The project's GOALS.md: in the working directory or a folder above it, up
    to the repository's root. Only its path; nothing here reads it."""
    import os
    from pathlib import Path
    try:
        here = Path(cwd or os.getcwd()).resolve()
        home = Path.home().resolve()
        for folder in (here, *here.parents):
            if (folder / GOALS_FILE).is_file():
                return str(folder / GOALS_FILE)
            if folder == home or (folder / ".git").exists():
                return None
    except (OSError, RuntimeError):
        pass
    return None


# A gist that names its project usually OPENS with it ("Garden 2026-05-01: …",
# "2026-05-01: Garden …"). Skip one leading date (with an optional time/range
# tail and a colon), then look at the first few words.
_LEADING_DATE = re.compile(r"^\s*\d{4}-\d{2}-\d{2}\S*:?\s*")
_HEAD_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9.&'_-]*")
_HEAD_WORDS = 4
MIN_ROWS_FOR_GIST_MATCH = 5


def _compact(s: str) -> str:
    """Fold a label or phrase for head matching: case, spaces, '-', '_' and a
    trailing '.' dropped, so 'Garden Planner' and 'GardenPlanner' meet."""
    return re.sub(r"[\s_\-]+", "", s or "").lower().rstrip(".")


def project_named_in_gist(store, gist: str | None) -> str | None:
    """The known project a gist names in its opening words, canonicalized — else
    None. Only labels the store already knows (stored or aliased) match, and only
    as whole words at the head of the gist (after one optional leading date), so
    a project mentioned mid-sentence never re-files a row. Longest match wins
    ('Garden Planner' beats 'Garden')."""
    if not gist:
        return None
    head = _LEADING_DATE.sub("", gist, count=1)
    words = _HEAD_WORD.findall(head[:200])[:_HEAD_WORDS]
    if not words:
        return None
    canon = project_canon_map(store)
    # Only ESTABLISHED labels: a label minted once or twice by accident (an
    # ordinary word like a language or vendor name) must not capture every gist
    # that happens to open with that word. Owner-declared aliases always count.
    established = {_norm(p) for p, n in _stored_label_counts(store)
                   if n >= MIN_ROWS_FOR_GIST_MATCH}
    for group in alias_groups(store):
        established |= group
    compact = {_compact(k): v for k, v in canon.items()
               if _compact(k) and (k in established or _norm(v) in established)}
    for n in range(len(words), 0, -1):
        hit = compact.get(_compact("".join(words[:n])))
        if hit:
            return hit
    return None


def _is_host_memory_dir(path) -> bool:
    """A host AI's own memory/config directory (e.g. ~/.claude/…/memory) — where
    an agent edits its notes, not a project. Its basename says nothing about
    what the work was."""
    from pathlib import Path
    try:
        p = Path(path).resolve()
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        return False
    try:
        rel = p.relative_to(home)
    except ValueError:
        return False
    return bool(rel.parts) and rel.parts[0] in {".claude", ".codex", ".gemini"}


def project_of_name(store, name: str | None) -> tuple[bool, str | None]:
    """(held, project) for a write under `name`: whether a memory already holds
    that name, and its project. A new edition with no project given keeps its
    chain's (field note 2026-12-14: editions written from different folders
    each took their folder's label, so one note changed project halfway)."""
    if not name:
        return False, None
    row = store.conn.execute("SELECT project FROM memory WHERE name = ?",
                             (name,)).fetchone()
    return (row is not None), (row[0] if row else None)


def project_for_write(store, gist: str | None, cwd: str | None = None) -> tuple[str | None, str]:
    """The project an unlabeled `store` call should be filed under, and why.

    Precedence: a known project named at the head of the gist ('gist') > the
    working directory, when its name is a known project and it is not a host
    AI's memory directory ('cwd') > none. The gist wins because agents in one
    project routinely run the CLI from another directory (the memory tool's
    own install, a host memory folder); the gist is what the agent actually
    wrote about."""
    named = project_named_in_gist(store, gist)
    if named:
        return named, "gist"
    import os
    where = cwd or os.getcwd()
    if _is_host_memory_dir(where):
        return None, ""
    from_cwd = known_project_for_cwd(store, where)
    return (from_cwd, "cwd") if from_cwd else (None, "")


def declarable_labels(store) -> set[str]:
    """Labels a prompt can name to declare a project: the store's distinct
    project values plus every alias label. Topics are deliberately excluded — too
    many are structural words ("reference", "milestone") that would false-trigger
    — but a project's friendly name is reachable by adding it as an alias."""
    out: set[str] = set()
    for (p,) in store.conn.execute(
            "SELECT DISTINCT project FROM memory "
            "WHERE project IS NOT NULL AND project <> ''"):
        out.add(_norm(p))
    for g in alias_groups(store):
        out |= g
    out.discard("")
    return out


def detect_active_project(store, prompt: str) -> str | None:
    """The project a prompt declares, or None. Requires BOTH a declaration cue
    and a known declarable label so an incidental mention doesn't change context.
    When several labels appear, the earliest in the prompt wins ("switch to
    videos" → videos); at the same position the LONGEST label wins, so a
    multi-word alias beats a prefix of itself ("R&D Lab" over "R&D") instead
    of the answer depending on set iteration order.

    Returns the CANONICAL spelling, not the words typed: a project has one name
    however the user reaches for it, so declaring "R&D" reports RAndDLab."""
    if not prompt or not _CUE.search(prompt):
        return None
    labels = declarable_labels(store)
    if not labels:
        return None
    low = prompt.lower()
    best, best_key = None, None
    for lab in labels:
        m = re.search(r"\b" + re.escape(lab) + r"\b", low)
        if not m:
            continue
        key = (m.start(), -len(lab))
        if best_key is None or key < best_key:
            best, best_key = lab, key
    return canonical_project(store, best) if best else None


def session_active_project(store, session_id: str | None) -> str | None:
    """The sticky active context declared earlier this session, or None."""
    if not session_id:
        return None
    return (get_config(store, _SESSION_KEY + session_id, "") or "").strip() or None


def maybe_set_session_project(store, session_id: str | None,
                              prompt: str) -> str | None:
    """If `prompt` declares a project, persist it as this session's sticky active
    context and return it; else return None and leave any prior value in place.
    Best-effort — a read-only store just skips the write."""
    if not session_id:
        return None
    lab = detect_active_project(store, prompt)
    if lab:
        try:
            set_config(store, _SESSION_KEY + session_id, lab)
        except Exception:
            pass
    return lab
