"""Running and stopping members (capability registry, loop 2).

The registry holds what SHOULD be running; it starts, stops and sends
nothing. Three standard shapes:

  * Wanted state and a keeper loop (controllers, supervisors). A member the
    owner marked `always` is wanted unless it was stopped on purpose. A
    member the owner admitted with the keeping function for a computer (at
    most one per computer, and any member at all, or none) asks `wanted`
    on its own schedule, says `starting NAME` and carries out the start line.
  * Counted leases. An on-demand member is wanted while some member (or the
    owner, or a hosted login) is listed as using it.
  * A generation counter. A stop on purpose or a give-up is lifted by moving
    `lifts` up by one, so "try again" never compares clocks between computers.

Give-up is worked out from the record, never stored: one restart; down again
within GIVE_UP_WINDOW (or never up within CLAIM) and it is left down until a
lift. A keeper that reports nothing still cannot restart in a loop.

Where no member keeps a computer, or its keeper is down, nothing is started
behind anyone's back: the item goes on the owner's list (the top of
`registry map`, one `brief` line), and an agent on that computer is given the
start line to carry out itself.

Each computer is believed only about itself: who said `starting` or `not now`
is this computer's own record (`reg_run`), reported upward with its up and
down. Who is using whom (`reg_use`) is member data: the server's copy.
"""

from __future__ import annotations

import json
import time

from . import capability as cap
from .tasks import _line

GIVE_UP_WINDOW = 600          # down again this soon after a restart: gave up
CLAIM = 300                   # "being started": nobody else starts it meanwhile
HOLDER_GRACE = 1800           # a down holder's use still counts this long
UNUSED_AFTER = 1800           # an on-demand member nobody used this long: offered
QUIET_AFTER_NOT_NOW = 1800    # "still working": not offered as unused again for this
OUTSIDER_LAPSE = 86400        # a use by a non-member lapses unrenewed after this,
                              # and a member's once its computer is silent this long
USE_KEEP = 30 * 86400         # ended uses are kept this long
RUNS_KEPT = 20                # `starting` rows, and `not-now` rows, kept per member
SLACK = 60                    # seconds: a session that came up with a start

WHATS = ("starting", "not-now")


# ------------------------------------------------------------------ reading

def _home(p: dict) -> str | None:
    loc = p.get("location") or []
    return cap.computer_slug(loc[0]["value"]) if loc and loc[0].get("kind") == "computer" \
        else None


class View:
    """Everything one answer needs, read once: members, uses, runs."""

    def __init__(self, conn, here: str | None, now: float | None = None):
        self.conn, self.now = conn, now or time.time()
        self.here = cap.computer_slug(here) if here and here != cap.HOSTED else here
        self.members = cap.all_providers(conn) if conn is not None else []
        self.by_uid = {p["uid"]: p for p in self.members}
        self.by_name = {p["name"]: p for p in self.members}
        self.uses: dict[str, list[dict]] = {}
        self.runs: dict[str, list[dict]] = {}
        if conn is None:
            return
        if cap._has_table(conn, "reg_use"):
            for r in conn.execute("SELECT * FROM reg_use ORDER BY began, id"):
                self.uses.setdefault(r["uid"], []).append(dict(r))
        local = cap._has_table(conn, "reg_run")
        remote = cap._has_table(conn, "reg_remote_run")
        for p in self.members:
            if self.is_local(p):
                rows = conn.execute("SELECT * FROM reg_run WHERE uid = ? ORDER BY at DESC, "
                                    "id DESC", (p["uid"],)).fetchall() if local else []
            else:
                rows = conn.execute("SELECT * FROM reg_remote_run WHERE uid = ? AND "
                                    "computer = ? ORDER BY at DESC, id DESC",
                                    (p["uid"], _home(p) or "")).fetchall() if remote else []
            self.runs[p["uid"]] = [dict(r) for r in rows]

    def is_local(self, p: dict) -> bool:
        if self.here == cap.HOSTED:
            return False
        return self.here is None or _home(p) == self.here

    def seen(self, p: dict) -> tuple[str, float | None, dict | None]:
        """("up" | "down" | "quiet" | "unknown", since, session). Unknown is
        never down: nothing is asked of anyone about it."""
        if p.get("kind") != "session" or not _home(p):
            return "unknown", None, None
        if len(p.get("location") or []) < 2:
            return "unknown", None, None              # can't be recognized
        now = self.now
        if self.is_local(p):
            st = p.get("state")
            if not st:
                return "down", None, None
            if st.get("ended_at"):
                return "down", st["ended_at"], st
            last = max(st.get("last_active") or 0, st.get("checked_at") or 0,
                       st.get("started_at") or 0)
            if now - last > cap.SILENT_AFTER:
                return "quiet", last, st
            return "up", st.get("started_at"), st
        heard, r = p.get("heard"), p.get("remote")
        if not heard or now - heard > cap.HEARD_WITHIN:
            return "unknown", heard, None
        if r and not r.get("ended_at"):
            return "up", r.get("started_at"), r
        return "down", (r or {}).get("ended_at"), r

    def keeper(self, comp: str | None) -> dict | None:
        if not comp:
            return None
        for p in self.members:
            if p.get("keeper") and p["status"] == "confirmed" and _home(p) == comp:
                return p
        return None

    def keeper_state(self, k: dict | None) -> str | None:
        """"up", "down" or "unknown"; None with no keeper. Only a keeper known
        to be down is treated as down: a program, or one whose computer has
        not been heard from, may well be doing its work."""
        if k is None:
            return None
        s = self.seen(k)[0]
        return s if s in ("up", "down") else "unknown"

    def name_of(self, use: dict) -> str:
        p = self.by_uid.get(use.get("by_uid")) if use.get("by_uid") else None
        return p["name"] if p else (_line(use.get("by") or "someone", 40)
                                    + (" (a hosted login)" if use.get("hosted") else ""))

    def use_counts(self, u: dict) -> tuple[bool, float | None]:
        """(counts now, when it stopped counting)."""
        if u.get("ended"):
            return False, u["ended"]
        holder = self.by_uid.get(u.get("by_uid")) if u.get("by_uid") else None
        if holder is not None:
            s, since, _ = self.seen(holder)
            if s == "down" and since and self.now - since > HOLDER_GRACE:
                return False, since + HOLDER_GRACE
            if s == "down" and not since and self.now - u["renewed"] > HOLDER_GRACE:
                return False, u["renewed"] + HOLDER_GRACE
            if not self.is_local(holder) and _home(holder):
                # its computer may be off for good: unknown is not down, but it
                # can't keep a member wanted for ever either
                last = max(holder.get("heard") or 0, u["renewed"])
                if self.now - last > OUTSIDER_LAPSE:
                    return False, last + OUTSIDER_LAPSE
            return True, None
        if self.now - u["renewed"] > OUTSIDER_LAPSE:
            return False, u["renewed"] + OUTSIDER_LAPSE
        return True, None


def status(v: View, p: dict) -> dict:
    """What the registry works out about one member (design 4.4). Keys:
    kind (n/a, up, used, unused, outside, held, gave-up, being-started,
    start, quiet, unknown, down), wanted, clause (one line for the map),
    and what each kind needs."""
    home = _home(p)
    out = {"p": p, "name": p["name"], "home": home, "kind": "n/a", "wanted": False,
           "clause": None, "users": [], "dropped": []}
    if p["status"] != "confirmed":
        return out
    now = v.now
    uses = []
    for u in v.uses.get(p["uid"], []):
        counts, stopped = v.use_counts(u)
        uses.append((u, counts, stopped))
    users = [u for u, c, _ in uses if c]
    out["users"] = [v.name_of(u) for u in users]
    out["dropped"] = [(u, s) for u, c, s in uses if not c and not u.get("ended")]
    always = p.get("run") == "always"
    held = bool(p.get("held_at"))
    wanted = not held and (always or bool(users))
    out["wanted"] = wanted
    s, since, sess = v.seen(p)
    out["seen"], out["since"] = s, since
    if held:                        # any kind of member, wherever it lives
        out["kind"] = "held"
        out["clause"] = (f"stopped on purpose by {cap._who(p.get('held_by'))} "
                         f"{cap._ago(p['held_at'], now)}"
                         + (f": {p['held_why']}" if p.get("held_why") else "")
                         + ("; still up" if s == "up" else ""))
        return out
    if p.get("kind") != "session" or not home:
        if users:
            out["clause"] = "used by " + ", ".join(out["users"])
        return out
    runs = v.runs.get(p["uid"], [])
    out["runs"] = runs
    last_start = next((r for r in runs if r["what"] == "starting"), None)
    out["last_start"] = last_start
    last = runs[0] if runs else None
    not_now = last if last and last["what"] == "not-now" else None
    out["not_now"] = not_now
    # it came up with that start when its session shows life since then. Not
    # by when the session first started: a start line may resume an old one
    came_up = False
    if sess and last_start:
        life = max(sess.get("started_at") or 0, sess.get("last_active") or 0,
                   sess.get("checked_at") or 0)
        ended_at = sess.get("ended_at")
        came_up = life >= last_start["at"] - SLACK \
            and (not ended_at or ended_at >= last_start["at"])
    keeper = v.keeper(home)
    out["keeper"] = keeper
    if s == "up":
        via = came_up and (sess.get("started_at") or 0) <= last_start["at"] + CLAIM + SLACK
        if users:
            out["kind"] = "used"
            out["clause"] = "used by " + ", ".join(out["users"])
        elif p.get("run") == "on-demand" and not via:
            out["kind"] = "outside"     # the owner opened it: never offered as unused
            out["note"] = "started outside the registry: never offered as unused"
        elif p.get("run") == "on-demand":
            stops = [st for _, _, st in uses if st] or [sess.get("started_at") or now]
            quiet = not_now and now - not_now["at"] < QUIET_AFTER_NOT_NOW
            if now - max(stops) >= UNUSED_AFTER and not quiet:
                out["kind"] = "unused"
                last_u = max(uses, key=lambda x: x[2] or 0)[0] if uses else None
                out["clause"] = "no one is using it" + (
                    f" (last used by {v.name_of(last_u)})" if last_u else "")
                out["last_user"] = v.name_of(last_u) if last_u else None
            else:
                out["kind"] = "up"
        else:
            out["kind"] = "up"
            if always:
                out["clause"] = "always" + (f"; {keeper['name']} restarts it"
                                            if keeper and keeper["uid"] != p["uid"] else "")
        return out
    if s == "unknown":
        out["kind"] = "unknown"
        return out
    claimed = last_start and now - last_start["at"] <= CLAIM and not came_up
    if claimed:                     # said below for one that is down
        started = (f"being started by {cap._who(last_start.get('by'))} since "
                   f"{cap._when(last_start['at'], now)}")
    if s == "quiet" and claimed:
        out.update(kind="being-started", clause=started)
        return out
    # started since the owner last lifted it, long enough ago, and no sign of it
    never_up = (wanted and last_start and not came_up
                and now - last_start["at"] > CLAIM
                and (last_start.get("lifts") or 0) == (p.get("lifts") or 0))
    if s == "quiet" and not never_up:
        out["kind"] = "quiet" if wanted else "down"
        if wanted:
            out["clause"] = f"no sign since {cap._when(since, now)}: check before starting"
        return out
    # down
    if last_start and (last_start.get("lifts") or 0) == (p.get("lifts") or 0):
        ended = (sess or {}).get("ended_at") if came_up else None
        if came_up and ended and ended - last_start["at"] <= GIVE_UP_WINDOW:
            out.update(kind="gave-up", gave_up=(last_start["at"], ended))
        elif never_up:
            out.update(kind="gave-up", gave_up=(last_start["at"], None))
        if out["kind"] == "gave-up":
            a, b = out["gave_up"]
            out["clause"] = (f"gave up {cap._when(b or a, now)}: restarted {cap._when(a, now)}, "
                             + (f"down again {cap._when(b, now)}" if b else "never came up")
                             + "; on the owner's list")
            return out
    if claimed:
        out.update(kind="being-started", clause=started)
        return out
    if wanted:
        out["kind"] = "start"
        if users:
            first = min(users, key=lambda u: u["began"])
            out["clause"] = (f"asked for by {', '.join(out['users'])} "
                             f"{cap._ago(first['renewed'], now)}")
            # the keeper's list says why: it is what a keeper weighs
            why = next((u["why"] for u in users if u.get("why")), None)
            detail = out["clause"] + (f': "{why}"' if why else "")
        else:
            out["clause"] = "always" + (f"; {keeper['name']} restarts it"
                                        if keeper and keeper["uid"] != p["uid"] else "")
            detail = "always" + (f"; down since {cap._when(since, now)}" if since else "")
        if not_now:
            said = (f"; {cap._who(not_now.get('by'))} said not now "
                    f"{cap._ago(not_now['at'], now)}"
                    + (f": {not_now['why']}" if not_now.get("why") else ""))
            out["clause"] += said
            detail += said
        out["detail"] = detail
        return out
    out["kind"] = "down"
    return out


def statuses(v: View) -> dict[str, dict]:
    return {p["name"]: status(v, p) for p in v.members}


# ------------------------------------------------------------- the owner's list

def owner_lines(v: View, st: dict[str, dict] | None = None) -> list[str]:
    """The things nobody but the owner can settle. Shown, never sent."""
    st = st or statuses(v)
    now = v.now
    L, kept_down = [], set()
    comps = sorted({_home(p) for p in v.members if _home(p)})
    for comp in comps:
        k = v.keeper(comp)
        k_s = st.get(k["name"]) if k else None
        k_seen = v.keeper_state(k)
        if k and k_seen == "down":
            since = k_s.get("since") if k_s else None
            L.append(f"{k['name']}, the keeper of {comp}, is down"
                     + (f" since {cap._when(since, now)}" if since else "")
                     + f": nothing on {comp} is being kept")
            kept_down.add(k["name"])
        nobody = k is None or k_seen == "down"
        for p in v.members:
            if _home(p) != comp:
                continue
            s = st[p["name"]]
            if s["kind"] == "gave-up":
                a, b = s["gave_up"]
                L.append(f"{p['name']} on {comp} gave up: restarted {cap._when(a, now)}, "
                         + (f"down again {cap._when(b, now)}" if b else "never came up")
                         + f". `registry start {p['name']}` to try again")
            elif s["kind"] in ("start", "quiet") and nobody and p["name"] not in kept_down:
                who = f"nobody keeps {comp}" if k is None else f"its keeper {k['name']} is down"
                if s["users"]:
                    first = min((u for u in v.uses.get(p["uid"], []) if not u.get("ended")),
                                key=lambda u: u["began"], default=None)
                    at = f" at {cap._when(first['began'], now)}" if first else ""
                    L.append(f"{p['name']} on {comp} was asked for by "
                             f"{', '.join(s['users'])}{at}; nobody there can start it")
                else:
                    since = s.get("since")
                    L.append(f"{p['name']} on {comp} should always run and is down"
                             + (f" since {cap._when(since, now)}" if since else "")
                             + f"; {who}")
            elif s["kind"] == "start" and not p.get("start_how") and not nobody:
                # its keeper is there and can do nothing about it
                L.append(f"{p['name']} on {comp} should be running, is down, and has no "
                         "start line")
    return L


def brief_line(conn, here: str | None) -> str | None:
    """One line for `brief` while the owner's list is not empty. Never raises."""
    try:
        if conn is None or not cap.has_registry(conn):
            return None
        n = len(owner_lines(View(conn, here)))
    except Exception:
        return None
    if not n:
        return None
    return (f"registry: {n} thing{'s' if n != 1 else ''} wait{'' if n != 1 else 's'} "
            "for the owner: `registry map`")


def own_profile_line(conn, session_id: str | None) -> str | None:
    """One line for the `brief` of a member's own session while its entry says
    neither what it is good at nor an example: a need in other words than its
    one-line purpose then finds nobody. Whoever is the member can best say it,
    and may (a profile is a claim, not a limit). Never raises."""
    from .core import one_line
    try:
        if conn is None or not session_id or not cap.has_registry(conn):
            return None
        r = conn.execute(
            "SELECT p.name, p.purpose FROM reg_state s JOIN reg_provider p "
            "ON p.id = s.provider_id WHERE s.session_id = ? AND s.ended_at IS NULL "
            "AND p.status != 'retired' AND COALESCE(p.good_at, '') = '' "
            "AND COALESCE(p.examples, '[]') = '[]' LIMIT 1", (session_id,)).fetchone()
    except Exception:
        return None
    if r is None:
        return None
    return (f'registry: your entry {r[0]} says only "{one_line(r[1], 60)}". Others find you '
            "by its words: `registry set " + r[0] + ' --good-at "..." --example "..."`')


# ------------------------------------------------------------- the keeper's list

def wanted(conn, here: str, computer: str | None = None,
           now: float | None = None) -> dict:
    """The lookup a keeper asks: for one computer, what to start, what to
    leave down, what nobody uses, and what is being started."""
    v = View(conn, here, now)
    comp = cap.computer_slug(computer or here)
    st = statuses(v)
    k = v.keeper(comp)
    out = {"computer": comp, "keeper": k["name"] if k else None,
           "keeper_up": v.keeper_state(k) == "up", "keeper_state": v.keeper_state(k),
           "start": [], "leave_down": [], "unused": [], "being_started": []}
    for p in v.members:
        if _home(p) != comp:
            continue
        s = st[p["name"]]
        item = {"name": p["name"], "clause": s.get("detail") or s["clause"], "start": p.get("start_how"),
                "stop": p.get("stop_how"), "reach": _reach(p), "run": p.get("run"),
                "users": s["users"]}
        if s["kind"] in ("start", "quiet"):
            if s["kind"] == "quiet":
                item["check_first"] = True
            if s.get("not_now"):
                n = s["not_now"]
                item["not_now"] = {"by": n.get("by"), "at": n["at"], "why": n.get("why")}
            out["start"].append(item)
        elif s["kind"] in ("held", "gave-up") and s.get("seen") != "up" \
                and p.get("kind") == "session":
            out["leave_down"].append(item)
        elif s["kind"] == "unused":
            out["unused"].append(item)
        elif s["kind"] == "being-started":
            out["being_started"].append(item)
    return out


def _reach(p: dict) -> str | None:
    a = (p.get("addresses") or [None])[0]
    if a:
        return " ".join(x for x in (a.get("method"), a.get("endpoint")) if x)
    st = p.get("state") or p.get("remote") or {}
    return st.get("reach")


def wanted_lines(res: dict, mine: str | None = None, now: float | None = None) -> list[str]:
    now = now or time.time()
    comp = res["computer"]
    if res["keeper"]:
        head = f"{comp}: kept by {res['keeper']}" + (" (this session)" if mine == res["keeper"]
                                                     else {"down": " (down)", "unknown":
                                                           " (its state is not known)"}
                                                     .get(res["keeper_state"], ""))
    else:
        head = f"{comp}: no keeper"
    L = [head]

    def item_lines(it, start=False, stop=False):
        out = [f"  {it['name']}" + (f"; {it['clause']}" if it.get("clause") else "")]
        if it.get("check_first"):
            out[-1] += "; check it is really down before starting"
        if start and it.get("start"):
            out.append(f"    start: {it['start']}")
        if start and not it.get("start"):
            out.append("    no start line: nobody can start it from the registry")
        if stop:
            out.append("    ask it first" + (f": {it['reach']}" if it.get("reach") else "")
                       + (f"    stop: {it['stop']}" if it.get("stop") else ""))
        return out
    for key, label, kw in (("start", "start", {"start": True}),
                           ("leave_down", "leave down", {}),
                           ("unused", "unused", {"stop": True}),
                           ("being_started", "being started", {})):
        L.append(f"{label}:")
        items = res[key]
        if not items:
            L.append("  (none)")
        for it in items:
            L.extend(item_lines(it, **kw))
    if res["start"]:
        L.append("Before each start: `registry starting NAME`, then carry out the line it "
                 "prints. Not now: `registry not-now NAME \"why\"`.")
    return L


# ------------------------------------------------------------------ writes

def _uid_row(conn, name: str):
    pid = cap._need(conn, name)
    return conn.execute("SELECT * FROM reg_provider WHERE id = ?", (pid,)).fetchone()


def hold(conn, name: str, *, by: str | None, why: str | None = None) -> dict:
    """Stop on purpose: no keeper starts it until it is lifted. Stops nothing
    itself: whoever asked carries out the stop line, or asks the member. One
    already stopped stays as it is, with who stopped it and why: "already"."""
    pid = cap._need(conn, name)
    w = cap._one("why", why)
    with cap._writing(conn):
        now = time.time()
        if conn.execute("SELECT held_at FROM reg_provider WHERE id = ?", (pid,)).fetchone()[0]:
            return {**cap.get(conn, name), "already": True}
        conn.execute("UPDATE reg_provider SET held_by = ?, held_at = ?, held_why = ?, "
                     "updated_at = ? WHERE id = ?", (by or "unknown", now, w, now, pid))
        cap._event(conn, pid, "stopped on purpose" + (f": {w}" if w else ""), by)
    return cap.get(conn, name)


def lift(conn, name: str, *, by: str | None) -> dict:
    """Lift a stop on purpose or a give-up: try again once. Only the owner
    does, whoever placed the stop: the caller makes sure of it (the command
    line asks on a terminal)."""
    pid = cap._need(conn, name)
    with cap._writing(conn):
        now = time.time()
        conn.execute("UPDATE reg_provider SET held_by = NULL, held_at = NULL, held_why = NULL, "
                     "lifts = lifts + 1, updated_at = ? WHERE id = ?", (now, pid))
        cap._event(conn, pid, "lifted", by)
    return cap.get(conn, name)


def _record_run(conn, p: dict, what: str, by, for_whom, why, now) -> None:
    conn.execute("INSERT INTO reg_run(uid, what, by, for_whom, why, at, lifts) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (p["uid"], what, by, for_whom, why, now, p.get("lifts") or 0))
    # each kind on its own: a give-up hangs on the latest `starting` row, which
    # no number of `not-now` rows may push out
    conn.execute("DELETE FROM reg_run WHERE uid = ? AND what = ? AND id NOT IN (SELECT id "
                 "FROM reg_run WHERE uid = ? AND what = ? ORDER BY at DESC, id DESC LIMIT ?)",
                 (p["uid"], what, p["uid"], what, RUNS_KEPT))
    cap._event(conn, p["id"], what + (f": {why}" if why else ""), by)


def starting(conn, name: str, *, by: str | None, here: str,
             now: float | None = None) -> dict:
    """"I am about to carry out its start line." One write, single winner,
    and the one place every bound is checked. Returns {"name", "start"}."""
    cap.ensure(conn)
    here_s = cap.computer_slug(here)
    with cap._writing(conn):
        now = now or time.time()
        v = View(conn, here_s, now)
        p = v.by_name.get(cap.clean_name(name))
        if p is None:
            pid = cap._pid(conn, name)
            p = next((x for x in v.members if x["id"] == pid), None)
        if p is None:
            raise cap.RegistryError(f"no provider named '{cap.clean_name(name)}' "
                                    "(`registry list` shows them)")
        n = p["name"]
        if p["status"] != "confirmed":
            raise cap.RegistryError(f"{n} is not admitted: only admitted members are started")
        if not p.get("start_how"):
            raise cap.RegistryError(f"{n} has no start line: nobody can start it from the "
                                    "registry")
        if _home(p) != here_s:
            raise cap.RegistryError(f"{n} lives on {_home(p) or 'no computer'}, not "
                                    f"{here_s}: only a session on its own computer starts it")
        s = status(v, p)
        if s["kind"] == "held":
            raise cap.RegistryError(f"{n} was {s['clause']}: leave it down")
        if s.get("seen") == "up":
            raise cap.RegistryError(f"{n} is up: a member that is up is not started again")
        if s["kind"] == "gave-up":
            raise cap.RegistryError(f"{n} {s['clause']}: leave it down; the owner lifts it")
        if s["kind"] == "being-started":
            raise cap.RegistryError(f"{n} is {s['clause']}: leave it to them")
        if not s["wanted"]:
            raise cap.RegistryError(f"nobody asked for {n}: `registry start {n} \"why\"` first")
        for_whom = "always" if p.get("run") == "always" and not s["users"] \
            else ", ".join(s["users"]) or "always"
        _record_run(conn, p, "starting", by, for_whom, None, now)
    return {"name": n, "start": p["start_how"], "for": for_whom}


def not_now(conn, name: str, *, by: str | None, why: str, here: str) -> dict:
    """"I looked and am leaving it as it is." Never counts toward give-up."""
    w = cap._one("why", why)
    if not w:
        raise cap.RegistryError("say why in a few words: `registry not-now NAME \"too hot\"`")
    from . import registry_sync as rs
    if rs.mirror_of(conn) and (found := rs.ip_in(w)):      # it goes up with this computer's report
        raise cap.RegistryError("the hosted registry holds no IP addresses: the reason has "
                                f"one ('{found}'). Use a host name or a session name instead")
    p = cap.get(conn, name)
    if _home(p) != cap.computer_slug(here):
        raise cap.RegistryError(f"{p['name']} lives on {_home(p) or 'no computer'}: only its "
                                "own computer says not now")
    with cap._writing(conn):
        _record_run(conn, p, "not-now", by, None, w, time.time())
    return p


def outcome_change(conn, name: str, outcome: str, note: str | None = None, *, by: str,
                   by_uid: str | None = None, here: str | None = None,
                   goal: str | None = None) -> dict | None:
    """How the caller's use of NAME went, as the `record` change to send before
    its release: what was asked is the reason the use was given. A part of the
    goal it was started under, else of `goal`, the caller's open one. None when the
    caller has no open use, so a release sent twice records once."""
    o = cap._choice("outcome", outcome, cap.OUTCOMES)
    if not o:
        raise cap.RegistryError("an outcome is needed: " + ", ".join(cap.OUTCOMES))
    n = cap._one("note", note)
    p = cap.get(conn, name)
    ids = _open_uses(conn, p["uid"], by, by_uid, here)
    if not ids:
        return None
    # the one asked for last: `start` renews a use, it does not add another
    why, under = conn.execute("SELECT why, goal FROM reg_use WHERE id IN "
                              f"({', '.join('?' * len(ids))}) ORDER BY renewed DESC, id DESC LIMIT 1", ids).fetchone()
    return {"op": "record", "name": name, "outcome": o, "note": n,
            "request": why or cap.NOT_SAID, "goal": under or goal, "by_uid": by_uid}


def let_go(conn, send, name: str, *, by: str, by_uid: str | None, here: str | None,
           outcome: str | None = None, note: str | None = None, goal: str | None = None,
           **extra):
    """`registry release`, for the command line and MCP alike: the outcome
    first, so a refused one leaves the use in place, then the release.
    `send(change)` gives (result, note). Returns (released, lines, note)."""
    from . import registry_sync as rs
    rec = outcome_change(conn, name, outcome, note, by=by, by_uid=by_uid, here=here,
                         goal=goal) if outcome else None
    waits = None
    if rec:
        _, waits = send({**rec, **extra})
        if waits and waits.startswith("the server refused"):
            return False, [f"{cap.get(conn, name)['name']} was not released: {waits}"], None
    res, said = send({"op": "release", "name": name, "by_uid": by_uid})
    recorded, late = bool(rec), []
    if waits:               # the outcome waited: the server may have answered since
        late = rs.refused(conn)
        recorded = not any(r["change"].get("op") == "record"
                           and r["change"].get("name") == name for r in late)
    lines = release_answer(conn, name, bool(res.get("ended")), here=here,
                           outcome=(rec or {}).get("outcome") or outcome,
                           recorded=recorded, note=note)
    if recorded and rec.get("goal"):
        from . import registry_goal as rg
        lines[0] = lines[0][:-1] + "; " + rg.filed_line({"uid": rec["goal"]}) + "."
    return True, lines + rs.refused_lines(late), said


def same_writer(stamp: str, by: str, here: str | None) -> bool:
    """Is the writer a row carries this caller? One fetched from the server
    carries its computer too, "NAME [COMPUTER]": the caller's when that is this
    computer, `here`, never when it is another one's session of that name."""
    if stamp == by:
        return True
    from .registry_sync import computer_of
    return bool(here) and stamp.startswith(by + " [") and stamp.endswith("]") \
        and computer_of(stamp[len(by) + 2:-1], "static", False) == cap.computer_slug(here)


def _open_uses(conn, uid: str, by: str, by_uid: str | None, here: str | None) -> list[int]:
    """The caller's open uses of a member: by member when it is one, else by the
    writer's name (`same_writer`)."""
    if by_uid:
        return [r[0] for r in conn.execute(
            "SELECT id FROM reg_use WHERE uid = ? AND by_uid = ? AND ended IS NULL ORDER BY id",
            (uid, by_uid))]
    return [r[0] for r in conn.execute(
        "SELECT id, by FROM reg_use WHERE uid = ? AND by_uid IS NULL AND ended IS NULL "
        "ORDER BY id",
        (uid,)).fetchall() if same_writer(r[1], by, here)]


def has_use(conn, p: dict, *, by: str, by_uid: str | None, here: str | None) -> bool:
    return bool(_open_uses(conn, p["uid"], by, by_uid, here))


def use(conn, name: str, *, by: str, by_uid: str | None = None, why: str | None = None,
        now: float | None = None, hosted: bool = False, here: str | None = None,
        goal: str | None = None, made: float | None = None) -> dict:
    """The caller needs NAME up: recorded, or renewed. One open use per user.
    `hosted`: a connector login asked, which the keeper is told. `goal`: the
    uid of the goal it is for. A use asked for again leaves a goal that is over
    behind: it is for something else now. `made`: when it was asked, if it waited."""
    from . import registry_goal as rg
    pid = cap._need(conn, name)
    w = cap._one("why", why)
    with cap._writing(conn):
        now = now or time.time()
        uid = conn.execute("SELECT uid FROM reg_provider WHERE id = ?", (pid,)).fetchone()[0]
        mine = _open_uses(conn, uid, by, by_uid, here)
        if mine:
            old = conn.execute("SELECT goal FROM reg_use WHERE id = ?", (mine[0],)).fetchone()[0]
            old = rg.get(conn, old) if old else None
            goal = goal or (old["uid"] if old and rg.state(old, made or now) == "open" else None)
            conn.execute("UPDATE reg_use SET renewed = ?, why = COALESCE(?, why), by = ?, "
                         "hosted = ?, goal = ? WHERE id = ?",
                         (now, w, by, int(hosted), goal, mine[0]))
        else:
            conn.execute("INSERT INTO reg_use(uid, by, by_uid, why, began, renewed, hosted, "
                         "goal) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (uid, by, by_uid, w, now, now, int(hosted), goal))
            cap._event(conn, pid, "used" + (f": {w}" if w else ""), by)
        rg.touch(conn, goal, made or now)
        conn.execute("DELETE FROM reg_use WHERE ended IS NOT NULL AND ended < ?",
                     (now - USE_KEEP,))
    return cap.get(conn, name)


def release(conn, name: str, *, by: str, by_uid: str | None = None,
            now: float | None = None, here: str | None = None) -> bool:
    """The caller no longer needs it. True when it had a use to end."""
    pid = cap._need(conn, name)
    with cap._writing(conn):
        now = now or time.time()
        uid = conn.execute("SELECT uid FROM reg_provider WHERE id = ?", (pid,)).fetchone()[0]
        n = conn.executemany("UPDATE reg_use SET ended = ?, ended_why = 'released' "
                             "WHERE id = ?", [(now, i) for i in _open_uses(
                                 conn, uid, by, by_uid, here)]).rowcount
        n = max(n, 0)               # -1 when there was none to end
        if n:
            cap._event(conn, pid, "released", by)
    return bool(n)


# ------------------------------------------------------------------ answers

SAY_HOW = "done|partly|declined|failed|wrong"
RELEASE_HINT = "`registry release {} --outcome " + SAY_HOW + " \"note\"`"


def start_answer(conn, name: str, *, here: str, caller_comp: str | None = None,
                 now: float | None = None, goal: dict | None = None) -> list[str]:
    """What `registry start NAME` says once the use is recorded."""
    from . import registry_goal as rg
    return _start_lines(conn, name, here=here, caller_comp=caller_comp, now=now) + [
        "when done: " + RELEASE_HINT.format(cap.get(conn, name)["name"]),
        rg.filed_line(goal) if goal else
        "using several for one goal? `registry goal open \"GOAL\"` keeps how it went"]


def _start_lines(conn, name: str, *, here: str, caller_comp: str | None = None,
                 now: float | None = None) -> list[str]:
    v = View(conn, here, now)
    p = v.by_name.get(cap.get(conn, name)["name"])
    s = status(v, p)
    n, comp = p["name"], _home(p)
    reach = _reach(p)
    if p.get("kind") != "session" or not comp:
        return [f"you are listed as using {n}.", f"start: {p['start_how']}"]
    if s.get("seen") == "up":
        return [f"{n} is up; you are listed as using it."
                + (f" Reach: {reach}" if reach else "")]
    if s["kind"] == "being-started":
        return [f"{n} is {s['clause']}; you are listed as using it."]
    k = v.keeper(comp)
    if s["kind"] == "unknown":
        why = "its place names no folder to know its session by" \
            if len(p.get("location") or []) < 2 else f"{comp} has not been heard from lately"
        return [f"you are listed as using {n}. Nobody can say whether it is up: {why}. "
                + (f"{k['name']} starts members on {comp} and sees this when it next looks."
                   if k is not None and k["uid"] != p["uid"]
                   else f"Nobody keeps {comp}: tell the owner if it is needed.")]
    lines = [f"you are listed as using {n}."]
    k_state = v.keeper_state(k)
    if k is not None and k_state != "down" and k["uid"] != p["uid"]:
        lines.append(f"{k['name']} starts members on {comp}"
                     + ("" if k_state == "up" else " (its own state is not known here)")
                     + " and sees this when it next looks." + (f" To be quicker, message it: {_reach(k)}" if _reach(k)
                                 else ""))
        if s.get("not_now"):
            nn = s["not_now"]
            lines.append(f"{cap._who(nn.get('by'))} said not now {cap._ago(nn['at'], v.now)}"
                         + (f": {nn['why']}" if nn.get("why") else ""))
        return lines
    who = f"nobody keeps {comp}" if k is None else f"its keeper {k['name']} is down"
    if caller_comp and cap.computer_slug(caller_comp) == comp:
        lines.append(f"{who}. If you can carry out the start line yourself, run "
                     f"`registry starting {n}`, then: {p['start_how']}")
    else:
        lines.append(f"{who}, and nobody on {comp} can start it: it is on the owner's list. "
                     "Tell the owner.")
    return lines


def release_answer(conn, name: str, ended: bool, *, here: str | None,
                   outcome: str | None = None, recorded: bool = False,
                   note: str | None = None) -> list[str]:
    """`outcome`: the one given; `recorded`: whether it was kept."""
    v = View(conn, here)
    p = v.by_name.get(cap.get(conn, name)["name"])
    s = status(v, p)
    L = [f"released {p['name']}." if ended else f"you were not listed as using {p['name']}."]
    if recorded:
        L[0] = L[0][:-1] + f"; recorded: {outcome}."
    if s["users"]:
        L.append("still used by " + ", ".join(s["users"]) + ".")
    elif p.get("run") != "always":
        reach = _reach(p)
        L.append("no one else is using it; if it no longer serves a purpose, ask it"
                 + (f" ({reach})" if reach else "")
                 + (f", then: {p['stop_how']}" if p.get("stop_how") else "") + ".")
    if not recorded and (outcome or note or ended):
        L.append(("the outcome was not recorded" if outcome
                  else "your note was not kept: it needs an outcome" if note
                  else "how it went was not said")
                 + f"; to record it: `registry record {p['name']} --outcome "
                 + f"{outcome or SAY_HOW} \"what was asked\"`.")
    return L


def hold_answer(conn, name: str, *, here: str | None, already: bool = False) -> list[str]:
    v = View(conn, here)
    p = v.by_name.get(cap.get(conn, name)["name"])
    s = status(v, p)
    if already:
        L = [f"nothing changed: {p['name']} was already {s['clause'] or 'stopped on purpose'}."]
    else:
        L = [f"{p['name']} is stopped on purpose: no keeper starts it, and `registry start` "
             "answers with your reason. The registry did not close it: carry out its stop "
             "line, or ask it."]
    if s["users"]:
        L.append("listed as using it: " + ", ".join(s["users"]))
    reach = _reach(p)
    if reach:
        L.append(f"reach: {reach}")
    if p.get("stop_how"):
        L.append(f"stop: {p['stop_how']}")
    L.append("The owner lifts it with `registry start " + p["name"] + "` on a terminal.")
    return L


def blocked_lines(s: dict) -> list[str]:
    """`registry start` on a member stopped on purpose or given up."""
    n = s["name"]
    return [f"{n} was not started: {s['clause']}.",
            f"The owner lifts it: `registry start {n}` on the owner's terminal, answering yes."]


def mark_left_down(conn, here: str | None, members: list[dict]) -> None:
    """Say on each member whether it gave up, so no screen offers to start it."""
    if not any(p.get("start_how") for p in members):
        return
    v = View(conn, here)
    for p in members:
        p["left_down"] = p["name"] in v.by_name and \
            status(v, v.by_name[p["name"]])["kind"] == "gave-up"


def show_lines(v: View, p: dict) -> list[str]:
    """Lines `registry show` adds: keeper, stopped, uses, the last runs."""
    s = status(v, p)
    p["left_down"] = s["kind"] == "gave-up"     # for the state line above these
    L = []
    if p.get("held_at"):
        L.append(f"  {s['clause'] or 'stopped on purpose'}")
    elif s["kind"] in ("gave-up", "being-started", "unused") and s["clause"]:
        L.append(f"  {s['clause']}")
    elif s.get("note"):
        L.append(f"  {s['note']}")
    for u in v.uses.get(p["uid"], []):
        if u.get("ended"):
            continue
        counts, stopped = v.use_counts(u)
        L.append(f"  used by {v.name_of(u)} since {cap._ago(u['began'], v.now)}"
                 + (f": {u['why']}" if u.get("why") else "")
                 + ("" if counts else "; no longer counts (its user went away)"))
    for r in (v.runs.get(p["uid"]) or [])[:5]:
        L.append(f"  {r['what']} by {cap._who(r.get('by'))} {cap._ago(r['at'], v.now)}"
                 + (f" for {r['for_whom']}" if r.get("for_whom") else "")
                 + (f": {r['why']}" if r.get("why") else ""))
    return L


def run_rows(conn) -> list[dict]:
    """This computer's own `starting` / `not-now` rows, for the state report."""
    if not cap._has_table(conn, "reg_run"):
        return []
    return [dict(r) for r in conn.execute(
        "SELECT uid, what, by, for_whom, why, at, lifts FROM reg_run ORDER BY at")]


def as_json(res) -> str:
    return json.dumps(res, indent=2, default=str)
