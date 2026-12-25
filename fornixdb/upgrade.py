"""`fornixdb upgrade`: install a new version while AI sessions are still open.

A plain `pip install --upgrade` has two ways to go wrong. On Windows a running
`fornixdb-mcp.exe` can't be replaced, so pip fails halfway, and its rollback can
leave the old version broken too. And everywhere, a new version that doesn't
work is only noticed once the old one is gone.

What this does, in order, and stops at the first thing that isn't right:

  1. copies every store this machine knows, each copy checked;
  2. copies the installed program files;
  3. on Windows, renames the running programs out of the way. Windows refuses to
     delete or overwrite a running program, but lets it be renamed in place, and
     the sessions that use it carry on;
  4. runs pip;
  5. starts the new version, and lets it open COPIES of the stores;
  6. if 4 or 5 failed, puts the old program files back.

Open sessions keep the old version in memory until they are restarted. The real
stores are never touched here: the new version updates them when it first opens
them, as with any upgrade.

Every fact about the installation comes from a fresh interpreter started in an
empty folder, so a source checkout in the current directory can't be mistaken
for the installed package.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = "https://github.com/itdtllc/fornixdb"
LATEST = "https://api.github.com/repos/itdtllc/fornixdb/releases/latest"
KEEP = 3                        # upgrade backups kept
LOCK_STALE = 3600               # seconds after which a lock was left by a crash
_VERSION = re.compile(r"v?(\d+(?:\.\d+){1,3}(?:\.?(?:dev|a|b|rc)\d+)?)", re.I)
_ASIDE = ".old-"                # fornixdb-mcp.exe.old-20261213-204300

_PROBE = """
import importlib.metadata as m, json
try:
    d = m.distribution("fornixdb")
    out = {"version": d.version, "root": str(d.locate_file("")),
           "files": [str(d.locate_file(f)) for f in d.files or []],
           "direct": json.loads(d.read_text("direct_url.json") or "{}")}
except m.PackageNotFoundError:
    out = {}
print(json.dumps(out))
"""
_STARTS = """
import sys
import fornixdb, fornixdb.cli, fornixdb.adapters.mcp_server
import fornixdb.adapters.claude_code_recall
from fornixdb.core import MemoryStore
for p in sys.argv[1:]:
    s = MemoryStore(db_path=p)
    s.conn.execute("SELECT COUNT(*) FROM memory").fetchone()
    s.close()
print(fornixdb.__version__)
"""


class UpgradeError(RuntimeError):
    """Say this to the person; nothing was changed unless the text says so."""


def version_key(v: str) -> tuple:
    """1.9.0 < 1.10.0.dev1 < 1.10.0."""
    nums = re.match(r"\d+(?:\.\d+)*", v)
    parts = [int(x) for x in nums[0].split(".")] if nums else []
    rest = v[nums.end():] if nums else v
    digits = re.findall(r"\d+", rest)
    return (*(parts + [0] * 4)[:4], 0 if rest else 1, int(digits[0]) if digits else 0)


# ------------------------------------------------------- the installation

def _python(args: list[str], *, timeout: float, env: dict | None = None,
            python: str | None = None) -> subprocess.CompletedProcess:
    """Run this environment's Python in an empty folder."""
    full = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    full.update({"PYTHONIOENCODING": "utf-8", **(env or {})})
    with tempfile.TemporaryDirectory(prefix="fornixdb-upgrade-") as empty:
        return subprocess.run([python or sys.executable, *args], cwd=empty, env=full,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def installed() -> dict:
    """{version, root, files, direct} of the installed package, {} when none."""
    r = _python(["-c", _PROBE], timeout=60)
    if r.returncode:
        raise UpgradeError("could not read the installed version: " + _tail(r, 3))
    return json.loads(r.stdout.strip().splitlines()[-1])


def _tail(r: subprocess.CompletedProcess, n: int = 15) -> str:
    return "\n".join(((r.stdout or "") + "\n" + (r.stderr or "")).strip().splitlines()[-n:])


def latest_version() -> str:
    """The newest release on GitHub. The only request this module makes itself,
    and it says nothing about this machine or its stores."""
    import urllib.request
    req = urllib.request.Request(LATEST, headers={"User-Agent": "fornixdb",
                                                  "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            tag = str(json.loads(r.read(1_000_000)).get("tag_name") or "")
    except (OSError, ValueError) as e:
        # Python's own certificate check can fail where git's works (a Windows
        # Python without the issuer certificate: CERTIFICATE_VERIFY_FAILED), and
        # the install itself goes through git, so ask git for the tags instead.
        tag = _latest_tag_from_git()
        if tag is None:
            raise UpgradeError(f"could not ask GitHub for the newest version ({e}). Nothing "
                               "was changed. You can name one: `fornixdb upgrade 1.20.0`") from e
    m = _VERSION.fullmatch(tag)
    if not m:
        raise UpgradeError(f"GitHub's newest release has an unexpected name: {tag[:40]!r}")
    return m[1]


def _latest_tag_from_git() -> str | None:
    """The highest plain release tag (vX.Y.Z, no dev/rc) on the repository, read
    with `git ls-remote`; None when git is missing or can't reach it."""
    try:
        r = subprocess.run(["git", "ls-remote", "--tags", "--refs", REPO + ".git"],
                           capture_output=True, text=True, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode:
        return None
    best = None
    for line in r.stdout.splitlines():
        m = re.fullmatch(r"[0-9a-f]{40}\s+refs/tags/v(\d+)\.(\d+)\.(\d+)", line.strip())
        if m:
            key = tuple(int(x) for x in m.groups())
            best = max(best or key, key)
    return "v" + ".".join(map(str, best)) if best else None


def plan(have: dict, source: str | None) -> dict:
    """What to hand to pip: {"args", "version" (None = not known yet), "what"},
    or {"nothing": why} when there is nothing to do."""
    if not have:
        raise UpgradeError("FornixDB isn't installed in this Python environment "
                           f"({sys.executable}); it runs from a folder. Update that folder.")
    if not any(f.replace("\\", "/").endswith(".dist-info/RECORD") for f in have["files"]):
        raise UpgradeError("this installation has no list of its files, so it could not be "
                           "put back if something went wrong. Install once with "
                           f"`{sys.executable} -m pip install --force-reinstall ...`")
    direct = have.get("direct") or {}
    if (direct.get("dir_info") or {}).get("editable"):
        return _plan_folder(have, direct.get("url") or "", source)
    if source is None:
        v = latest_version()
        if version_key(v) <= version_key(have["version"]):
            return {"nothing": f"FornixDB {have['version']} is the newest version"
                    if v == have["version"] else
                    f"FornixDB {have['version']} is newer than the newest release ({v})"}
        return _release(v)
    m = _VERSION.fullmatch(source)
    if m:
        if m[1] == have["version"]:
            return {"nothing": f"FornixDB {m[1]} is already installed"}
        return _release(m[1])
    if re.match(r"(git\+)?https://", source):
        return {"args": [source], "version": None, "what": source}
    p = Path(source).expanduser()
    if not p.exists():
        raise UpgradeError(f"no version, file or https address: {source}")
    return {"args": [str(p.resolve())], "version": None, "what": str(p)}


def _release(v: str) -> dict:
    # the release's archive, so git doesn't have to be installed
    return {"args": [f"{REPO}/archive/refs/tags/v{v}.zip"], "version": v,
            "what": f"FornixDB {v} from GitHub"}


def _plan_folder(have: dict, url: str, source: str | None) -> dict:
    """Installed with `pip install -e`: the folder IS the program. Which version
    is checked out there stays the person's business."""
    from urllib.parse import urlsplit
    from urllib.request import url2pathname
    folder = Path(url2pathname(urlsplit(url).path))
    how = (f"This installation runs from the folder {folder}. Get the new version there "
           "first:\n  git fetch --tags --force\n  git checkout v<version>\n"
           "then run `python -m fornixdb upgrade` again.")
    if source is not None:
        raise UpgradeError(how)
    try:
        text = (folder / "pyproject.toml").read_text(encoding="utf-8")
        v = re.search(r'^version\s*=\s*"([^"]+)"', text, re.M)[1]
    except (OSError, TypeError) as e:
        raise UpgradeError(f"can't read the version in {folder}") from e
    if v == have["version"]:
        return {"nothing": f"FornixDB {v} is installed and is what the folder holds.\n{how}"}
    return {"args": ["-e", str(folder)], "version": v, "what": f"FornixDB {v} in {folder}"}


# ---------------------------------------------------------------- backups

def backups_dir() -> Path:
    return Path(os.environ.get("FORNIXDB_HOME", "") or "~/.fornixdb").expanduser() \
        / "upgrade-backups"


def known_stores(db: str | None) -> list[Path]:
    """Every store on this machine: the one named, the default, the shared tier
    and the registered ones, with a server's credentials where there are any."""
    from .cli import registered_consumer_stores
    from .db import default_db_path, shared_db_path
    temp = {str(Path(p).resolve()) for p in (tempfile.gettempdir(), "/tmp", "/var/tmp")
            if os.path.isdir(p)}
    named = [Path(db).expanduser()] if db else []
    if named and not named[0].is_file():
        raise UpgradeError(f"no store at {named[0]}")
    asked = [*named, default_db_path(), Path(shared_db_path())]
    extra = [p for p in registered_consumer_stores()
             if not any(str(p.resolve()).startswith(t + os.sep) for t in temp)]
    out, seen = [], set()
    for p in [*asked, *extra]:
        for f in (p, p.with_name("auth.db")):
            if f.is_file() and str(f.resolve()) not in seen:
                seen.add(str(f.resolve()))
                out.append(f.resolve())
    return out


def back_up_stores(stores: list[Path], into: Path) -> list[Path]:
    from .backup import _copy
    need = sum(p.stat().st_size for p in stores) * 2     # a copy, and a copy to test on
    if shutil.disk_usage(into).free < need + 50_000_000:
        raise UpgradeError(f"not enough free disk space to back up the stores "
                           f"({need // 1_000_000} MB needed). Nothing was changed.")
    out, lines = [], []
    for i, p in enumerate(stores, 1):
        dest = into / f"{i}-{p.name}"
        try:
            _copy(p, dest)
        except Exception as e:
            raise UpgradeError(f"could not back up {p} ({e}). Nothing was changed.") from e
        out.append(dest)
        lines.append(f"{dest.name}\t{p}")
    (into / "where-they-belong.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def save_program(have: dict, into: Path) -> list[tuple[Path, Path]]:
    """Copy the installed files. Returns [(copy, original)]."""
    root, saved = Path(have["root"]).resolve(), []
    for f in have["files"]:
        src = Path(os.path.abspath(f))
        if src.suffix == ".pyc" or not src.is_file():
            continue
        try:
            rel = Path("site") / src.relative_to(root)
        except ValueError:
            rel = Path("scripts") / src.name
        dest = into / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        saved.append((dest, src))
    return saved


def _rename(src: Path, dest: Path) -> None:
    """A virus scanner can hold a file for a moment: try a few times."""
    for wait in (0.2, 0.5, 1, 2, None):
        try:
            return os.rename(src, dest)
        except PermissionError:
            if wait is None:
                raise
            time.sleep(wait)


def _programs(have: dict) -> list[Path]:
    return [p for p in (Path(os.path.abspath(f)) for f in have["files"])
            if re.fullmatch(r"fornixdb[\w-]*\.exe", p.name, re.I)]


def users_of(path: Path) -> list[str]:
    """Windows: the programs that have this file open, as "name (process N)",
    from its Restart Manager. Only asked, nothing is closed. [] when it can't say."""
    try:
        import ctypes
        from ctypes import wintypes as w

        class Info(ctypes.Structure):               # RM_PROCESS_INFO
            _fields_ = [("pid", w.DWORD), ("started", w.FILETIME),
                        ("name", w.WCHAR * 256), ("service", w.WCHAR * 64),
                        ("kind", ctypes.c_int), ("status", w.ULONG),
                        ("session", w.DWORD), ("restartable", w.BOOL)]
        rm = ctypes.WinDLL("rstrtmgr")
        session, key = w.DWORD(), ctypes.create_unicode_buffer(33)
        if rm.RmStartSession(ctypes.byref(session), 0, key):
            return []
        try:
            if rm.RmRegisterResources(session, 1, (w.LPCWSTR * 1)(str(path)), 0, None, 0, None):
                return []
            needed, n, why = w.UINT(), w.UINT(32), w.DWORD()
            found = (Info * 32)()
            if rm.RmGetList(session, ctypes.byref(needed), ctypes.byref(n), found,
                            ctypes.byref(why)):
                return []
            return [f"{p.name or 'a program'} (process {p.pid})" for p in found[:n.value]]
        finally:
            rm.RmEndSession(session)
    except (ImportError, AttributeError, OSError, ValueError):
        return []


def move_aside(have: dict, stamp: str) -> list[Path]:
    """Windows: rename the programs in their own folder (a move to another drive
    would be a copy and a delete, and the delete fails). Also removes those an
    earlier upgrade left, if nothing uses them any more."""
    moved = []
    for exe in _programs(have):
        for old in exe.parent.glob(exe.name + _ASIDE + "*"):
            try:
                old.unlink()
            except OSError:
                pass                          # its session is still open
        if exe.is_file():
            aside = exe.with_name(exe.name + _ASIDE + stamp)
            try:
                _rename(exe, aside)
            except PermissionError as e:
                who = ", ".join(users_of(exe))
                raise UpgradeError(
                    f"{exe} can't be moved out of the way: a program has it open"
                    + (f". Using it now: {who}" if who else f" ({e})")
                    + ". Close the AI session it belongs to, then try again.") from e
            moved.append(aside)
    return moved


def put_back(have: dict, saved: list[tuple[Path, Path]], stamp: str) -> None:
    """Make the installation exactly what `save_program` copied."""
    root = Path(have["root"]).resolve()
    keep = {str(orig) for _, orig in saved}
    was_here = any(root / "fornixdb" in orig.parents for _, orig in saved)
    mine = [*root.glob("fornixdb-*.dist-info"), *root.glob("__editable__*fornixdb-*"),
            *root.glob("__editable___fornixdb_*"), *root.glob("~ornixdb*")]
    if was_here or (root / "fornixdb" / "__init__.py").is_file():
        mine.append(root / "fornixdb")
    for p in mine:
        for f in ([p] if p.is_file() else sorted(p.rglob("*"), reverse=True)):
            if str(f) in keep:
                continue
            try:
                f.rmdir() if f.is_dir() else f.unlink()
            except OSError:
                pass                          # a folder that isn't empty, or in use
        try:
            if p.is_dir():
                p.rmdir()
        except OSError:
            pass
    for copy, orig in saved:
        orig.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(copy, orig)
        except PermissionError:
            if orig.is_file() and orig.read_bytes() == copy.read_bytes():
                continue
            _rename(orig, orig.with_name(f"{orig.name}{_ASIDE}{stamp}-new"))
            shutil.copy2(copy, orig)


# --------------------------------------------------------------- the check

def check_new(copies: list[Path], want: str | None, windows: bool) -> str:
    """Start the new version and let it open copies of the stores. Returns its
    version; raises UpgradeError when anything about it is wrong."""
    now = installed()
    if not now:
        raise UpgradeError("the new version is not there after the installation")
    if want and now["version"] != want:
        raise UpgradeError(f"version {now['version']} was installed, not {want}")
    gone = [p.name for p in _programs(now) if not p.is_file()]
    if windows and (gone or not _programs(now)):
        raise UpgradeError("the new version has no " + (", ".join(gone) or "programs"))
    with tempfile.TemporaryDirectory(prefix="fornixdb-upgrade-") as d:
        tries = [shutil.copy2(c, d) for c in copies if not c.name.endswith("-auth.db")]
        # nothing here may reach the real home, registry, shared tier or a server
        r = _python(["-c", _STARTS, *tries], timeout=900, env={
            "FORNIXDB_HOME": d, "FORNIXDB_REGISTRY": "off", "FORNIXDB_SYNC": "off",
            "FORNIXDB_SHARED_DB": os.path.join(d, "none.db"), "FORNIXDB_VECTORS": "off"})
    if r.returncode:
        raise UpgradeError("the new version does not start, or can't open a copy of your "
                           "memories:\n" + _tail(r))
    got = r.stdout.strip().splitlines()[-1]
    if got != now["version"]:
        raise UpgradeError(f"the program says it is {got}, its installation {now['version']}")
    return got


# ------------------------------------------------------------------ the run

class _Lock:
    """One upgrade at a time: two sessions may be told to upgrade at once."""

    def __init__(self, folder: Path):
        self.path = folder / "running.lock"

    def __enter__(self):
        for again in (True, False):
            try:
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                return self
            except FileExistsError:
                try:
                    old = time.time() - self.path.stat().st_mtime > LOCK_STALE
                    if again and old:
                        self.path.unlink()
                        continue
                except OSError:
                    pass
                raise UpgradeError("another upgrade is running. If none is, delete "
                                   f"{self.path}") from None

    def __exit__(self, *exc):
        try:
            self.path.unlink()
        except OSError:
            pass


def _prune(folder: Path) -> None:
    mine = sorted(p for p in folder.iterdir()
                  if p.is_dir() and re.match(r"\d{8}-\d{6}-from-", p.name))
    for p in mine[:-KEEP]:
        shutil.rmtree(p, ignore_errors=True)


def run(source: str | None = None, *, db: str | None = None, check: bool = False,
        say=print, windows: bool = os.name == "nt") -> int:
    """The command. Returns its exit status."""
    have = installed()
    todo = plan(have, source)
    if "nothing" in todo:
        say(todo["nothing"])
        return 0
    if check:
        say(f"installed: {have['version']}\navailable: {todo['what']}\n"
            "`fornixdb upgrade` installs it")
        return 0
    if _python(["-m", "pip", "--version"], timeout=60).returncode:
        raise UpgradeError("this Python environment has no pip, so another tool installed "
                           "FornixDB (uv or pipx?). Upgrade it with that tool. Nothing was "
                           "changed.")
    if not windows and not os.access(have["root"], os.W_OK):
        raise UpgradeError(f"no permission to change {have['root']}. Nothing was changed.")
    from .db import _restrict_to_owner_path
    folder = backups_dir()
    for p in (folder.parent, folder):
        if not p.exists():
            p.mkdir(parents=True, mode=0o700)
            _restrict_to_owner_path(p, is_dir=True)
    with _Lock(folder):
        stamp = time.strftime("%Y%m%d-%H%M%S")
        mine = folder / f"{stamp}-from-{have['version']}"
        mine.mkdir(mode=0o700)
        _restrict_to_owner_path(mine, is_dir=True)
        try:
            stores = known_stores(db)
            copies = back_up_stores(stores, mine)
            say(f"backed up {len(copies)} file{'s' if len(copies) != 1 else ''} "
                f"of memories to {mine}")
            saved = save_program(have, mine / "program")
        except BaseException:
            shutil.rmtree(mine, ignore_errors=True)       # half a backup helps nobody
            raise
        say(f"installing {todo['what']} ...")
        try:
            moved = move_aside(have, stamp) if windows else []
            r = _python(["-m", "pip", "install", "--disable-pip-version-check",
                         "--no-input", *todo["args"]], timeout=1800)
            if r.returncode:
                raise UpgradeError("pip could not install it:\n" + _tail(r))
            new = check_new(copies, todo["version"], windows)
        except BaseException as e:                        # Ctrl-C included
            say("that did not work; putting the old version back ...")
            _undo(have, saved, stamp, mine)
            if isinstance(e, (UpgradeError, OSError, subprocess.TimeoutExpired)):
                raise UpgradeError(f"{e}\nFornixDB {have['version']} is back and works. "
                                   "Your memories were not touched.") from e
            raise
        _prune(folder)
    if new == have["version"]:
        say(f"FornixDB {new} is installed")
    else:
        say(f"FornixDB {have['version']} -> {new}")
    say("Restart your AI apps and sessions when it suits you, soon: until then they use "
        "the old version. Restart the FornixDB server too, if this machine runs one.")
    if moved:
        say("(The programs they still use were renamed, and go away at the next upgrade.)")
    say("`fornixdb doctor` lists anything the new version does differently.")
    return 0


def _undo(have: dict, saved: list, stamp: str, mine: Path) -> None:
    why = None
    try:
        put_back(have, saved, stamp)
        back = installed()
        r = _python(["-c", _STARTS], timeout=120)
        if back.get("version") != have["version"] or r.returncode:
            why = _tail(r, 5) or f"version is {back.get('version')}"
    except Exception as e:
        why = str(e)
    if why:
        raise UpgradeError(
            f"the old version could not be put back ({why}).\nClose your AI apps and run: "
            f'"{sys.executable}" -m pip install --force-reinstall '
            f"{REPO}/archive/refs/tags/v{have['version']}.zip\n"
            f"Your memories are safe; copies and the old program files are in {mine}")
