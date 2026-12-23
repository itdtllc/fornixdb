"""Background sync on a system timer.

A store that syncs fetches its notes when something starts a sync: a prompt, a
memory read, a session end. A session that runs for hours without any of those
(a monitor woken only by other sessions) then never sees a note left for it.
So a syncing store also gets a timer from the operating system that runs
`fornixdb sync --quiet` every few minutes, outside every AI session:

  * macOS    a launchd agent in ~/Library/LaunchAgents
  * Windows  a Task Scheduler task for the current user, run hidden (pythonw)
  * other    a line in the user's crontab

The timer writes nothing into any session, so it costs no context: a note just
lands in the store before a session looks for it. A run that finds a sync
already going quits at once. `fornixdb sync timer off` turns it off for this
store and keeps it off; `sync off` removes it with the rest of sync.

Set FORNIXDB_TIMER=off to never touch the system timer (the test suite does).
"""
from __future__ import annotations

import hashlib
import os
import plistlib
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

INTERVAL_MIN = 10
_META = "sync_timer"          # "off" = the owner turned it off; else on


def disabled_by_env() -> bool:
    return os.environ.get("FORNIXDB_TIMER", "").strip().lower() in ("off", "0", "no", "false")


# The timer's own run has no console (pythonw), and it asks schtasks whether the
# task is current: without this every such run opens a window. 0 off Windows.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _key(db_path) -> str:
    from .sync import store_key
    return hashlib.sha256(store_key(db_path).encode()).hexdigest()[:12]


def label(db_path) -> str:
    return f"com.fornixdb.sync.{_key(db_path)}"


def task_name(db_path) -> str:
    return f"FornixDB sync {_key(db_path)}"


def _interpreter() -> str:
    exe = Path(sys.executable)
    if os.name == "nt":                      # no console window every 10 minutes
        w = exe.with_name("pythonw.exe")
        if w.exists():
            return str(w)
    return str(exe)


def command(db_path) -> list[str]:
    """What the timer runs. A system timer starts without the shell's
    environment, so a sync config moved by FORNIXDB_HOME or
    FORNIXDB_SYNC_CONFIG travels on the command line."""
    from .sync import config_path
    path = str(Path(db_path).expanduser().resolve())
    cmd = [_interpreter(), "-m", "fornixdb", "--db", path, "sync", "--quiet"]
    cfg = config_path().resolve()
    if cfg != (Path.home() / ".fornixdb" / "sync.json").resolve():
        cmd += ["--config", str(cfg)]
    reg = _registry_arg()
    if reg is not None:
        cmd += ["--registry", reg]
    return cmd


def _registry_arg() -> str | None:
    """FORNIXDB_REGISTRY as the timer must carry it, or None for the default.
    Without it the timer's run would register the store in the default
    registry, beside (or instead of) the one the owner moved it to."""
    from .db import DEFAULT_REGISTRY, REGISTRY_ENV
    raw = os.environ.get(REGISTRY_ENV, "").strip()
    if not raw:
        return None
    if raw == "off":
        return "off"
    p = Path(raw).expanduser().resolve()
    return None if p == Path(DEFAULT_REGISTRY).expanduser().resolve() else str(p)


def _platform() -> str:
    if sys.platform == "darwin":
        return "launchd"
    if os.name == "nt":
        return "schtasks"
    return "cron"


# ------------------------------------------------------------------ launchd

def _plist_path(db_path) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{label(db_path)}.plist"


def _launchd_domain() -> str:
    # os.getuid exists only on POSIX; launchd only runs on macOS anyway
    return f"gui/{getattr(os, 'getuid', lambda: 0)()}"


def _launchd_install(db_path, run) -> None:
    p = _plist_path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    body = {"Label": label(db_path), "ProgramArguments": command(db_path),
            "StartInterval": INTERVAL_MIN * 60, "RunAtLoad": False,
            "ProcessType": "Background", "LowPriorityIO": True,
            "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null"}
    run(["launchctl", "bootout", _launchd_domain(), str(p)], capture_output=True)
    p.write_bytes(plistlib.dumps(body))
    r = run(["launchctl", "bootstrap", _launchd_domain(), str(p)],
            capture_output=True, text=True)
    if r.returncode:
        r = run(["launchctl", "load", "-w", str(p)], capture_output=True, text=True)
    if r.returncode:
        raise OSError(f"launchctl could not load {p}: {(r.stderr or r.stdout).strip()}")


def _launchd_installed(db_path, run) -> list[str] | None:
    p = _plist_path(db_path)
    if not p.exists():
        return None
    try:
        args = plistlib.loads(p.read_bytes()).get("ProgramArguments")
    except Exception:
        return None
    r = run(["launchctl", "print", f"{_launchd_domain()}/{label(db_path)}"],
            capture_output=True, text=True)
    return list(args) if r.returncode == 0 and args else None


def _launchd_remove(db_path, run) -> bool:
    p = _plist_path(db_path)
    if not p.exists():
        return False
    run(["launchctl", "bootout", _launchd_domain(), str(p)], capture_output=True)
    p.unlink(missing_ok=True)
    return True


# ---------------------------------------------------------------- schtasks

def _xml_escape(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def task_xml(db_path) -> str:
    cmd = command(db_path)
    args = subprocess.list2cmdline(cmd[1:])
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>FornixDB: fetch notes for this computer</Description></RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <Repetition><Interval>PT{INTERVAL_MIN}M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>
      <StartBoundary>2026-01-01T00:00:00</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
    <Hidden>true</Hidden>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>{_xml_escape(cmd[0])}</Command><Arguments>{_xml_escape(args)}</Arguments></Exec>
  </Actions>
</Task>
"""


def _schtasks_install(db_path, run) -> None:
    fd, name = tempfile.mkstemp(prefix="fornixdb-task-", suffix=".xml")
    os.close(fd)
    try:
        Path(name).write_text(task_xml(db_path), encoding="utf-16")
        r = run(["schtasks", "/Create", "/TN", task_name(db_path), "/XML", name, "/F"],
                capture_output=True, text=True, creationflags=NO_WINDOW)
    finally:
        Path(name).unlink(missing_ok=True)
    if r.returncode:
        raise OSError(f"schtasks could not create the task: {(r.stderr or r.stdout).strip()}")
    import json
    rec = _task_record(db_path)
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text(json.dumps(command(db_path)), encoding="utf-8")


def _task_record(db_path) -> Path:
    """What was registered, kept beside the sync config: `schtasks /Query`
    prints in a console code page that differs by machine, so it is only
    asked whether the task exists."""
    from .sync import config_path
    return config_path().parent / f"timer-{_key(db_path)}.json"


def _schtasks_installed(db_path, run) -> list[str] | None:
    r = run(["schtasks", "/Query", "/TN", task_name(db_path)],
            capture_output=True, text=True, creationflags=NO_WINDOW)
    if r.returncode:
        return None
    try:
        import json
        cmd = json.loads(_task_record(db_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []                      # a task we can't vouch for: rewritten
    return cmd if isinstance(cmd, list) else []


def _schtasks_remove(db_path, run) -> bool:
    r = run(["schtasks", "/Delete", "/TN", task_name(db_path), "/F"],
            capture_output=True, text=True, creationflags=NO_WINDOW)
    _task_record(db_path).unlink(missing_ok=True)
    return r.returncode == 0


# -------------------------------------------------------------------- cron

def _cron_marker(db_path) -> str:
    return f"# fornixdb-sync {_key(db_path)}"


def _cron_lines(run) -> list[str]:
    r = run(["crontab", "-l"], capture_output=True, text=True)
    return (r.stdout or "").splitlines() if r.returncode == 0 else []


def _cron_write(lines: list[str], run) -> None:
    body = "\n".join(lines) + ("\n" if lines else "")
    r = run(["crontab", "-"], input=body, capture_output=True, text=True)
    if r.returncode:
        raise OSError(f"crontab: {(r.stderr or r.stdout).strip()}")


def _cron_install(db_path, run) -> None:
    mark = _cron_marker(db_path)
    keep = [ln for ln in _cron_lines(run) if not ln.endswith(mark)]
    line = (f"*/{INTERVAL_MIN} * * * * " + shlex.join(command(db_path))
            + " >/dev/null 2>&1 " + mark)
    _cron_write(keep + [line], run)


def _cron_installed(db_path, run) -> list[str] | None:
    mark = _cron_marker(db_path)
    for ln in _cron_lines(run):
        if ln.endswith(mark):
            body = ln[: -len(mark)].split(None, 5)[-1]
            body = body.replace(" >/dev/null 2>&1", "").strip()
            try:
                return shlex.split(body)
            except ValueError:
                return None
    return None


def _cron_remove(db_path, run) -> bool:
    mark = _cron_marker(db_path)
    lines = _cron_lines(run)
    keep = [ln for ln in lines if not ln.endswith(mark)]
    if len(keep) == len(lines):
        return False
    _cron_write(keep, run)
    return True


_IMPL = {
    "launchd": (_launchd_install, _launchd_installed, _launchd_remove),
    "schtasks": (_schtasks_install, _schtasks_installed, _schtasks_remove),
    "cron": (_cron_install, _cron_installed, _cron_remove),
}


# ------------------------------------------------------------------- public

def install(db_path, run=subprocess.run) -> None:
    _IMPL[_platform()][0](db_path, run)


def installed(db_path, run=subprocess.run) -> list[str] | None:
    """The command the timer runs, or None when there is no timer."""
    try:
        return _IMPL[_platform()][1](db_path, run)
    except (OSError, subprocess.SubprocessError):
        return None


def remove(db_path, run=subprocess.run) -> bool:
    try:
        return _IMPL[_platform()][2](db_path, run)
    except (OSError, subprocess.SubprocessError):
        return False


def where() -> str:
    return {"launchd": "a launchd agent", "schtasks": "a Task Scheduler task",
            "cron": "a crontab line"}[_platform()]


def turned_off(conn) -> bool:
    r = conn.execute("SELECT value FROM meta WHERE key = ?", (_META,)).fetchone()
    return bool(r) and r[0] == "off"


def set_off(conn, off: bool) -> None:
    with conn:
        if off:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, 'off')", (_META,))
        else:
            conn.execute("DELETE FROM meta WHERE key = ?", (_META,))


def ensure(db_path, conn, run=subprocess.run) -> str | None:
    """Put the timer in place for a store that syncs, unless it was turned off
    (or FORNIXDB_TIMER=off). Rewrites one whose command went stale (a moved
    venv). Returns a line saying what it did, or None when nothing changed.
    Never raises: a timer that can't be set up leaves sync as it was."""
    from . import sync as sy
    if disabled_by_env() or turned_off(conn) or not sy.load(db_path):
        return None
    try:
        if installed(db_path, run) == command(db_path):
            return None
        install(db_path, run)
    except (OSError, subprocess.SubprocessError) as e:
        return f"could not set up the background sync timer: {e}"
    return (f"background sync: {where()} fetches notes every {INTERVAL_MIN} minutes "
            f"(`fornixdb sync timer off` stops it)")
