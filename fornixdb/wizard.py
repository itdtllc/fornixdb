"""Interactive configuration wizard — `fornixdb configure`.

A single command that walks the user through every user-selectable setting,
showing the current value (and letting Enter keep it), collects the desired
changes, then shows a diff and writes only after an explicit confirmation.
Nothing is written until the final "Apply?" yes.

The wizard is I/O-injected (``ask`` / ``out``) so it can be driven by a script
in tests without a real terminal.
"""

from __future__ import annotations

from . import levels
from .adapters.native_memory import (MODES as INGEST_MODES, ingest_mode,
                                      set_ingest_mode)
from .multistore import CAPTURE_MODES, capture_mode, get_config, set_config

_OFF = ("off", "0", "false", "no")
# every BUILT rung is offered (dogfood included — selecting one is the owner's
# call); planned rungs stay off the menu until they exist. Derived from the
# ladder so a newly built rung appears here without touching the wizard.
_RUNG_CHOICES = tuple(lv.id for lv in levels.LEVELS if lv.status != levels.PLANNED)


def _on(store, key: str, default: str = "on") -> str:
    return "off" if (get_config(store, key, default) or default).strip().lower() in _OFF else "on"


def _ask_keep(ask, out, label: str, current: str, choices: tuple[str, ...]) -> str:
    """Prompt once; Enter keeps `current`; re-prompt until a valid choice."""
    opts = "/".join(choices)
    while True:
        raw = ask(f"  {label} ({opts}) [{current}]: ").strip()
        if raw == "":
            return current
        low = raw.lower()
        for c in choices:
            if low == c.lower():
                return c
        out(f"    '{raw}' is not one of {opts} — try again")


def _ask_budget(ask, out, current: str) -> str:
    while True:
        raw = ask(f"  disk budget in MB (a number, or 'off') [{current}]: ").strip()
        if raw == "":
            return current
        if raw.lower() in ("off", "none"):
            return "off"
        try:
            if float(raw) > 0:
                return raw
        except ValueError:
            pass
        out(f"    '{raw}' is not a positive number or 'off' — try again")


def _ask_transcripts_path(ask, out, current: str) -> str:
    from pathlib import Path
    while True:
        raw = ask(f"  transcripts path (a directory, or 'off') [{current}]: ").strip()
        if raw == "":
            return current
        if raw.lower() in ("off", "none"):
            return "off"
        expanded = str(Path(raw).expanduser())
        if Path(expanded).is_dir():
            return expanded
        out(f"    '{raw}' is not an existing directory — try again (or 'off')")


def build_plan(store, ask, out, *, db_path=None) -> list[dict]:
    """Collect intended changes as {label, old, new, apply}. Pure prompting —
    no writes happen here."""
    plan: list[dict] = []

    # 1) operating level — the ladder rung controls auto-capture(L2)/proactive
    #    (L3)/rhythmic(L4)/parallel(L5) together, so we don't ask those
    #    separately.
    out("\nOperating level (memory↔thinking coupling):")
    out(levels.format_ladder(store))
    cur_rung, _ = levels.current_rung(store)
    rung = _ask_keep(ask, out, "set rung", cur_rung, _RUNG_CHOICES)
    if rung != cur_rung:
        plan.append({"label": "operating_level", "old": cur_rung, "new": rung,
                     "apply": lambda r=rung: levels.set_rung(store, r)})
    rung_idx = _RUNG_CHOICES.index(rung)

    # 1b) L5 flavor — the dissent ("tension:") line: when the field settles on a
    #     pattern, also show the strongest hit OUTSIDE it (the minority report).
    #     Only meaningful when the field runs, so only asked at L5.
    if "L5" in _RUNG_CHOICES and rung_idx >= _RUNG_CHOICES.index("L5"):
        cur = _on(store, "parallel_dissent", "off")
        new = _ask_keep(ask, out, "field dissent line (minority report)", cur,
                        ("on", "off"))
        if new != cur:
            plan.append({"label": "parallel_dissent", "old": cur, "new": new,
                         "apply": lambda v=new: set_config(store, "parallel_dissent", v)})

    # 2) capture flavor — only meaningful once auto-capture (L2) is on
    if rung_idx >= _RUNG_CHOICES.index("L2"):
        cur_cap = capture_mode(store)
        flavor_now = cur_cap if cur_cap in ("suggest", "auto") else "auto"
        flavor = _ask_keep(ask, out, "capture style", flavor_now, ("suggest", "auto"))
        if flavor != cur_cap:
            plan.append({"label": "capture_mode", "old": cur_cap, "new": flavor,
                         "apply": lambda v=flavor: set_config(store, "capture_mode", v)})

    # 3) session capture
    cur = _on(store, "session_capture")
    new = _ask_keep(ask, out, "session capture", cur, ("on", "off"))
    if new != cur:
        plan.append({"label": "session_capture", "old": cur, "new": new,
                     "apply": lambda v=new: set_config(store, "session_capture", v)})

    # 4) vectors (semantic recall vs keyword-only)
    cur = _on(store, "vectors")
    new = _ask_keep(ask, out, "vectors (semantic recall)", cur, ("on", "off"))
    if new != cur:
        plan.append({"label": "vectors", "old": cur, "new": new,
                     "apply": lambda v=new: set_config(store, "vectors", v)})

    # 5) ingest mode (following a host AI's native memory dir)
    cur = ingest_mode(store)
    new = _ask_keep(ask, out, "ingest mode", cur, INGEST_MODES)
    if new != cur:
        plan.append({"label": "ingest_mode", "old": cur, "new": new,
                     "apply": lambda v=new: set_ingest_mode(store, v)})

    # 6) disk budget + policy
    cur_budget = get_config(store, "disk_budget_mb") or "off"
    new_budget = _ask_budget(ask, out, cur_budget)
    if new_budget != cur_budget:
        plan.append({"label": "disk_budget_mb", "old": cur_budget, "new": new_budget,
                     "apply": lambda v=new_budget: set_config(store, "disk_budget_mb", v)})
    if new_budget != "off":
        from .budget import policy
        cur_pol = policy(store)                  # what applies now, set or not
        out("  at the cap, freeze stops saving new memories; prune forgets the")
        out("  least important ones for good.")
        new_pol = _ask_keep(ask, out, "at the cap", cur_pol, ("prune", "freeze"))
        if new_pol != cur_pol:
            plan.append({"label": "budget_policy", "old": cur_pol, "new": new_pol,
                         "apply": lambda v=new_pol: set_config(store, "budget_policy", v)})

    # 7) floor log — opt-in diagnostics (default off): record each push's and each
    #    explicit recall's cosine vs the floor it was tested against to
    #    floor_log.jsonl beside the store, so the relevance floors can be tuned from
    #    data (read it back with `fornixdb floor-stats --channel push|pull`). No
    #    effect on recall behavior; just instrumentation.
    cur = _on(store, "floor_log", "off")
    new = _ask_keep(ask, out, "floor log (push + recall cosine diagnostics)", cur,
                    ("on", "off"))
    if new != cur:
        plan.append({"label": "floor_log", "old": cur, "new": new,
                     "apply": lambda v=new: set_config(store, "floor_log", v)})

    # 7b) transcripts_path — the host AI's session-transcript directory. Dream's
    #     pass-open refreshes (use-credit + push-suppression) scan it to see which
    #     pushed memories actually earned downstream references; unset, those
    #     refreshes only run via an explicit `suppress --scan`. CAUTION printed to
    #     the user: memory ids collide across stores, so this must be set ONLY on
    #     the one store the host's hooks inject from — a foreign store scanning
    #     the same transcripts credits the wrong rows (live-caught 2026-07-03).
    cur = (get_config(store, "transcripts_path", "") or "").strip() or "off"
    out("\nTranscripts path (host transcript dir, e.g. ~/.claude/projects):")
    out("  lets dream's use-credit + push-suppression refreshes run automatically.")
    out("  Set it ONLY on the store that host's hooks inject from — ids collide")
    out("  across stores, so a second store scanning the same transcripts")
    out("  credits the wrong rows.")
    new = _ask_transcripts_path(ask, out, cur)
    if new != cur:
        val = "" if new == "off" else new
        plan.append({"label": "transcripts_path", "old": cur, "new": new,
                     "apply": lambda v=val: set_config(store, "transcripts_path", v)})

    # 8) MCP tools — which tools this store advertises to an AI. Core tools are
    #    always on; optional ones can be trimmed (smaller per-turn prompt).
    from .adapters.mcp_server import (TOOLS, set_tool_enabled, tool_tier,
                                      tools_disabled)
    disabled = set(tools_disabled(store))
    optional = [t for t in TOOLS if tool_tier(t["name"]) != "core"]
    n_on = sum(1 for t in TOOLS if t["name"] not in disabled)
    out(f"\nMCP tools: {n_on}/{len(TOOLS)} advertised "
        f"({len(optional)} optional, core always on).")
    out("  minimal leaves only saving and recall: no shared tasks, reminders or")
    out("  forgetting through MCP.")
    mode = _ask_keep(ask, out, "MCP tools", "keep", ("keep", "minimal", "custom"))
    if mode == "minimal":
        for t in optional:
            if t["name"] not in disabled:
                plan.append({"label": f"tool:{t['name']}", "old": "on", "new": "off",
                             "apply": lambda n=t["name"]: set_tool_enabled(store, n, False)})
    elif mode == "custom":
        out("  (core tools are always on and not shown; each option's full "
            "explanation is printed below it)")
        for t in optional:
            nm, cur = t["name"], ("off" if t["name"] in disabled else "on")
            out(f"\n  {nm}")
            out(f"    {t['description']}")
            new = _ask_keep(ask, out, "enable", cur, ("on", "off"))
            if new != cur:
                plan.append({"label": f"tool:{nm}", "old": cur, "new": new,
                             "apply": lambda n=nm, v=new: set_tool_enabled(store, n, v == "on")})

    # 9) Sync with the owner's own server — optional; local-only stays the
    #    default. Asked only for a real store file (sync is keyed by its path).
    if db_path:
        _sync_step(plan, store, ask, out, db_path)

    return plan


def _ask_mode(ask, out, current: str) -> str:
    out("  push: memories go up. Only corrections to what this store holds and")
    out("        notes left for this computer come back. `fornixdb recall")
    out("        --hosted` asks the server for the rest.")
    out("  both: every memory on the server is copied into this store too.")
    return _ask_keep(ask, out, "sync mode", current, ("push", "both"))


def _inbox_step(plan, ask, out, db_path, cfg, new_mode: str) -> None:
    """Notes left for this computer: on by default in push mode. Two-way
    fetches everything, so there is nothing to ask."""
    if new_mode != "push":
        return
    from . import sync as sy
    cur = "off" if (cfg or {}).get("inbox") is False else "on"
    out("  notes: an AI connected to your server can leave this computer a note.")
    new = _ask_keep(ask, out, "receive notes", cur, ("on", "off"))
    if new == cur:
        return

    def apply():
        c = sy.load(db_path)                 # as the steps before this left it
        sy.save(db_path, c["url"], c["token"], ca_file=c.get("ca_file"),
                insecure_lan=bool(c.get("insecure_lan")), mode=sy.mode(c),
                inbox="auto" if new == "on" else {})
    plan.append({"label": "receive notes", "old": cur, "new": new, "apply": apply})


def _timer_step(plan, store, ask, out, db_path) -> None:
    """The background timer that syncs every few minutes outside any session.
    On by default: the first sync sets it up. Asked here so an owner who wants
    no scheduled task can say so before one exists."""
    from . import timer as tm
    if tm.disabled_by_env():
        out("  background timer: off here (FORNIXDB_TIMER=off)")
        return
    cur = "off" if tm.turned_off(store.conn) else "on"
    out(f"  background timer: {tm.where()} runs a quiet sync every "
        f"{tm.INTERVAL_MIN} minutes,")
    out("  so notes arrive even when no AI session is open. Off = they arrive when")
    out("  a session syncs.")
    new = _ask_keep(ask, out, "background timer", cur, ("on", "off"))
    if new == cur:
        return

    def apply():
        tm.set_off(store.conn, new == "off")
        if new == "off":
            tm.remove(db_path)
        else:
            tm.ensure(db_path, store.conn)   # a store that doesn't sync yet: its first sync
    plan.append({"label": "background timer", "old": cur, "new": new, "apply": apply})


def _sync_step(plan, store, ask, out, db_path) -> None:
    from . import sync as sy
    from .push import PushError, base_url, check_transport, read_token
    cfg = sy.load(db_path)
    cur = cfg["url"] if cfg else "off"
    cur_mode = sy.mode(cfg) if cfg else "push"
    out("\nSync with your own FornixDB server (optional; see HOSTING.md):")
    out("  sends this store's memories to a server you run, and shares one task")
    out("  list between your computers. Off = local only.")
    while True:
        ans = ask(f"  sync [{cur}] (Enter keeps; a server URL turns it on; "
                  "'off' stops) ").strip()
        if not ans or ans == cur:
            if cfg:
                new = _ask_mode(ask, out, cur_mode)
                if new != cur_mode:
                    plan.append({"label": "sync mode", "old": cur_mode, "new": new,
                                 "apply": lambda: sy.set_mode(db_path, store.conn, new)})
                _inbox_step(plan, ask, out, db_path, cfg, new)
                _timer_step(plan, store, ask, out, db_path)
            return
        if ans.lower() == "off":
            if cfg:
                plan.append({"label": "sync", "old": cur, "new": "off",
                             "apply": lambda: (sy.forget(db_path),
                                               sy.disable_journal(store.conn))})
            return
        url = base_url(ans)
        try:
            check_transport(url)
        except PushError as e:
            out(f"  {e}  (a LAN server without TLS: use `fornixdb sync set "
                "--insecure-lan`)")
            continue
        tf = ask("  token file (from `server token create --out`): ").strip()
        try:
            token = read_token(tf or None)
        except (PushError, OSError) as e:
            out(f"  {e}")
            continue
        m = _ask_mode(ask, out, cur_mode)

        def apply(u=url, t=token):
            sy.set_mode(db_path, store.conn, m)      # no-op on a first setup
            sy.save(db_path, u, t, mode=m)
            sy.enable_journal(store.conn)
        plan.append({"label": "sync", "old": cur, "new": f"{url} ({m})", "apply": apply})
        _inbox_step(plan, ask, out, db_path, cfg, m)
        _timer_step(plan, store, ask, out, db_path)
        out("  (after applying, run `fornixdb sync` once, or let the next "
            "session end do it; that first sync also sets up the background "
            "timer, unless you turned it off)")
        return


def run_configure(store, *, ask=input, out=print, db_label: str = "",
                  db_path=None) -> dict:
    """Drive the wizard. Returns {applied: [labels], aborted: bool}."""
    out("FornixDB configuration wizard")
    if db_label:
        out(f"Store: {db_label}")
        out("(not this one? Ctrl-C and re-run with --db <path>)")
    out("Press Enter to keep the value in [brackets]; Ctrl-C aborts.")

    if store.frozen():
        ans = ask("\nStore is frozen (read-only). Unfreeze to make changes? [y/N] ").strip().lower()
        if ans not in ("y", "yes"):
            out("Left frozen — no changes made. (`config frozen off` to unlock later)")
            return {"applied": [], "aborted": True}
        set_config(store, "frozen", "off")
        out("Unfrozen.")

    try:
        plan = build_plan(store, ask, out, db_path=db_path)
    except (EOFError, KeyboardInterrupt):
        out("\nAborted — no changes made.")
        return {"applied": [], "aborted": True}

    if not plan:
        out("\nNo changes — every setting left as it was.")
        return {"applied": [], "aborted": False}

    out("\nAbout to change:")
    for c in plan:
        out(f"  {c['label']:<16} {c['old']} -> {c['new']}")
    confirm = ask(f"\nApply {len(plan)} change(s)? [y/N] ").strip().lower()
    if confirm not in ("y", "yes"):
        out("Aborted — no changes made.")
        return {"applied": [], "aborted": True}

    applied = []
    for c in plan:
        c["apply"]()
        applied.append(c["label"])
        out(f"  ✓ {c['label']} = {c['new']}")
    out(f"\nDone — {len(applied)} change(s) saved.")
    return {"applied": applied, "aborted": False}
