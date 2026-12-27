"""`fornixdb upgrade` against a real environment: a venv, pip, and wheels packed
from this package's own files. On Windows the MCP program is really running
while it is replaced, which is the case the command exists for."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import io
import json
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
import venv
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

os.environ["FORNIXDB_VECTORS"] = "off"

import fornixdb
from fornixdb import cli
from fornixdb import upgrade as up
from fornixdb.core import MemoryStore

PACKAGE = Path(fornixdb.__file__).resolve().parent
WINDOWS = os.name == "nt"


def make_wheel(folder: Path, version: str, *, change=None, requires: str = "") -> Path:
    """This package as version `version`; `change` edits files: {name: text}."""
    info = f"fornixdb-{version}.dist-info"
    files = {}
    for p in PACKAGE.rglob("*"):
        if p.is_file() and "__pycache__" not in p.parts:
            files["fornixdb/" + p.relative_to(PACKAGE).as_posix()] = p.read_bytes()
    init = files["fornixdb/__init__.py"].decode()
    files["fornixdb/__init__.py"] = init.replace(fornixdb.__version__, version).encode()
    for name, text in (change or {}).items():
        files[name] = text.encode()
    files[f"{info}/METADATA"] = (f"Metadata-Version: 2.1\nName: fornixdb\nVersion: {version}\n"
                                 + (f"Requires-Dist: {requires}\n" if requires else "")).encode()
    files[f"{info}/WHEEL"] = (b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\n"
                              b"Tag: py3-none-any\n")
    files[f"{info}/entry_points.txt"] = (
        b"[console_scripts]\nfornixdb = fornixdb.cli:main\n"
        b"fornixdb-mcp = fornixdb.adapters.mcp_server:main\n")
    files[f"{info}/RECORD"] = ("".join(f"{n},,\n" for n in files)
                               + f"{info}/RECORD,,\n").encode()
    out = folder / f"fornixdb-{version}-py3-none-any.whl"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for n, b in files.items():
            z.writestr(n, b)
    return out


class TestRealUpgrade(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.d = Path(cls.tmp.name).resolve()
        cls.wheels = cls.d / "wheels"
        cls.wheels.mkdir()
        cls.old = make_wheel(cls.wheels, "1.0.1")
        cls.new = make_wheel(cls.wheels, "1.0.2")
        cls.venv = cls.d / "venv"
        try:
            venv.create(cls.venv, with_pip=True)
        except (subprocess.CalledProcessError, OSError) as e:
            cls.tmp.cleanup()
            raise unittest.SkipTest(f"no venv with pip here: {e}")
        cls.bin = cls.venv / ("Scripts" if WINDOWS else "bin")
        cls.python = str(cls.bin / ("python.exe" if WINDOWS else "python"))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(dir=self.d))
        self.db = self.home / "fornix.db"
        s = MemoryStore(db_path=str(self.db))
        s.store("a fact about gears")
        s.close()
        self.env = {**os.environ, "FORNIXDB_HOME": str(self.home / "fdb"),
                    "FORNIXDB_REGISTRY": str(self.home / "fdb" / "stores.json"),
                    "FORNIXDB_SHARED_DB": str(self.home / "shared.db"),
                    "FORNIXDB_DB": str(self.db), "PIP_NO_INDEX": "1"}
        self.env.pop("PYTHONPATH", None)
        self.py("-m", "pip", "install", "-q", "--force-reinstall", str(self.old))
        self.before = self.files()

    def py(self, *args, ok=True):
        r = subprocess.run([self.python, *args], env=self.env, cwd=self.home,
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        if ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def version(self):
        return self.py("-m", "fornixdb", "--version").stdout.split()[-1]

    def files(self):
        """The installation, byte for byte (compiled files aside)."""
        site = Path(json.loads(self.py("-c", up._PROBE).stdout)["root"])
        out = {str(p.relative_to(site)): p.read_bytes() for p in site.rglob("*")
               if p.is_file() and "ornixdb" in str(p.relative_to(site)).split(os.sep)[0]
               and p.suffix != ".pyc"}
        out.update({p.name: p.read_bytes() for p in self.bin.iterdir()
                    if p.name.startswith("fornixdb") and up._ASIDE not in p.name})
        return out

    def running_server(self):
        """The MCP program, started and answering, as an AI app keeps it."""
        exe = self.bin / ("fornixdb-mcp.exe" if WINDOWS else "fornixdb-mcp")
        p = subprocess.Popen([str(exe)], env=self.env, cwd=self.home, text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL)

        def stop():
            p.stdin.close()
            try:
                p.wait(20)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
            p.stdout.close()
        self.addCleanup(stop)
        self.ask(p, 1)
        return p

    def ask(self, p, n):
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": "ping"}) + "\n")
        p.stdin.flush()
        self.assertEqual(json.loads(p.stdout.readline())["id"], n)

    def test_it_upgrades_while_a_session_is_open(self):
        server = self.running_server()
        r = self.py("-m", "fornixdb", "upgrade", str(self.new))
        self.assertIn("1.0.1 -> 1.0.2", r.stdout)
        self.assertEqual(self.version(), "1.0.2")
        self.ask(server, 2)                              # the open session carries on
        self.ask(self.running_server(), 1)               # and a new one starts
        (made,) = (self.home / "fdb" / "upgrade-backups").iterdir()
        c = sqlite3.connect(made / "1-fornix.db")
        try:
            self.assertEqual(c.execute("SELECT gist FROM memory").fetchall(),
                             [("a fact about gears",)])
        finally:
            c.close()

    def test_the_fornixdb_program_can_upgrade_itself(self):
        exe = self.bin / ("fornixdb.exe" if WINDOWS else "fornixdb")
        r = subprocess.run([str(exe), "upgrade", str(self.new)], env=self.env, cwd=self.home,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.version(), "1.0.2")

    def failed(self, wheel, why):
        server = self.running_server()
        r = self.py("-m", "fornixdb", "upgrade", str(wheel), ok=False)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(why, r.stderr)
        self.assertIn("1.0.1 is back and works", r.stderr)
        self.assertEqual(self.files(), self.before)
        self.assertEqual(self.version(), "1.0.1")
        self.ask(server, 2)

    def test_pip_failing_puts_the_old_version_back(self):
        self.failed(make_wheel(self.wheels, "1.0.3", requires="no-such-package-here"),
                    "pip could not install it")

    def test_a_version_that_does_not_start_is_taken_back(self):
        self.failed(make_wheel(self.wheels, "1.0.4", change={
            "fornixdb/extra.py": "", "fornixdb/adapters/mcp_server.py": "import nothing_here"}),
            "does not start")

    def test_a_version_that_cannot_open_the_memories_is_taken_back(self):
        core = (PACKAGE / "core.py").read_text(encoding="utf-8")
        self.failed(make_wheel(self.wheels, "1.0.5", change={
            "fornixdb/core.py": core + "\n\ndef _no(*a, **k):\n    raise OSError('bad store')\n"
                                       "MemoryStore.__init__ = _no\n"}), "bad store")
        c = sqlite3.connect(self.db)
        try:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM memory").fetchone()[0], 1)
        finally:
            c.close()


class TestPlan(unittest.TestCase):
    def have(self, version="1.5.0", **kw):
        return {"version": version, "root": "/x", "direct": {},
                "files": [f"/x/fornixdb-{version}.dist-info/RECORD"], **kw}

    def test_versions_compare_by_number(self):
        order = ["1.9.0", "1.10.0.dev1", "1.10.0.dev2", "1.10.0", "1.10.1", "2.0"]
        self.assertEqual(sorted(reversed(order), key=up.version_key), order)

    def test_the_newest_release(self):
        for latest, want in (("1.6.0", "v1.6.0.zip"), ("1.5.0", None), ("1.4.0", None)):
            with mock.patch.object(up, "latest_version", return_value=latest):
                p = up.plan(self.have(), None)
            if want:
                self.assertTrue(p["args"][0].endswith(want))
            else:
                self.assertIn("nothing", p)

    def test_a_named_version_needs_no_question_to_github(self):
        with mock.patch.object(up, "latest_version", side_effect=AssertionError):
            self.assertEqual(up.plan(self.have(), "v1.4.0")["version"], "1.4.0")
            self.assertIn("nothing", up.plan(self.have(), "1.5.0"))

    def test_the_answer_from_github_is_only_a_version(self):
        for tag in ("v1.6.0/../../evil", "", "latest", None):
            with mock.patch("urllib.request.urlopen",
                            return_value=io.BytesIO(json.dumps({"tag_name": tag}).encode())):
                with self.assertRaises(up.UpgradeError):
                    up.latest_version()
        with mock.patch("urllib.request.urlopen", side_effect=OSError("offline")), \
                mock.patch.object(up, "_latest_tag_from_git", return_value=None):
            with self.assertRaisesRegex(up.UpgradeError, "offline"):
                up.latest_version()

    def test_a_failed_certificate_check_asks_git_instead(self):
        # field report 2026-12-17: a Windows Python failed CERTIFICATE_VERIFY_FAILED
        # on the API while the git-based install itself worked
        sha = "0" * 40
        out = "\n".join(f"{sha}\trefs/tags/{t}" for t in
                        ("v1.9.0", "v1.20.0", "v1.3.10", "v2.0.0rc1", "junk"))
        done = subprocess.CompletedProcess([], 0, out, "")
        with mock.patch("urllib.request.urlopen",
                        side_effect=OSError("CERTIFICATE_VERIFY_FAILED")), \
                mock.patch.object(up.subprocess, "run", return_value=done):
            self.assertEqual(up.latest_version(), "1.20.0")
        with mock.patch.object(up.subprocess, "run", side_effect=FileNotFoundError("git")):
            self.assertIsNone(up._latest_tag_from_git())

    def test_what_it_will_not_touch(self):
        for have, source in (({}, None), (self.have(files=["/x/fornixdb.egg-info/PKG-INFO"]), None),
                             (self.have(), "no-such-file"), (self.have(), "http://plain/x.zip"),
                             (self.have(), "--index-url=https://x")):
            with self.assertRaises(up.UpgradeError):
                up.plan(have, source)

    def test_an_install_from_a_folder_follows_the_folder(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d).resolve() / "my clone"
            folder.mkdir()
            (folder / "pyproject.toml").write_text('[project]\nversion = "1.6.0"\n')
            direct = {"url": folder.as_uri(), "dir_info": {"editable": True}}
            p = up.plan(self.have(direct=direct), None)
            self.assertEqual((p["args"], p["version"]), (["-e", str(folder)], "1.6.0"))
            self.assertIn("git checkout",
                          up.plan(self.have("1.6.0", direct=direct), None)["nothing"])
            with self.assertRaisesRegex(up.UpgradeError, "git checkout"):
                up.plan(self.have(direct=direct), "1.7.0")


class TestPieces(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()

    def test_programs_are_renamed_in_place_and_cleaned_up_later(self):
        for n in ("fornixdb.exe", "fornixdb-mcp.exe", "pip.exe"):
            (self.d / n).write_text(n)
        left = self.d / ("fornixdb-mcp.exe" + up._ASIDE + "1")
        left.write_text("from last time")
        have = {"files": [str(self.d / n) for n in ("fornixdb.exe", "fornixdb-mcp.exe", "pip.exe")]}
        moved = up.move_aside(have, "2")
        self.assertEqual({p.name for p in self.d.iterdir()},
                         {"pip.exe", "fornixdb.exe.old-2", "fornixdb-mcp.exe.old-2"})
        self.assertEqual(len(moved), 2)

    def test_a_program_that_is_held_open_is_named(self):
        exe = self.d / "fornixdb-mcp.exe"
        exe.write_text("x")
        have = {"files": [str(exe)]}
        with mock.patch.object(up, "_rename", side_effect=PermissionError("in use")):
            with mock.patch.object(up, "users_of", return_value=["Python (process 7)"]), \
                    self.assertRaisesRegex(up.UpgradeError, r"Using it now: Python \(process 7\)"):
                up.move_aside(have, "2")
            with mock.patch.object(up, "users_of", return_value=[]), \
                    self.assertRaisesRegex(up.UpgradeError, "in use.*try again"):
                up.move_aside(have, "2")
        self.assertTrue(exe.is_file())

    def test_who_has_a_file_open(self):
        f = self.d / "held.txt"
        f.write_text("x")
        with f.open("rb"):
            who = " ".join(up.users_of(f))
        if WINDOWS:
            self.assertIn(f"(process {os.getpid()})", who)
        else:
            self.assertEqual(who, "")
        self.assertEqual(up.users_of(f), [])

    @unittest.skipUnless(WINDOWS, "only Windows refuses to rename an open file")
    def test_an_open_file_really_stops_it_and_is_named(self):
        exe = self.d / "fornixdb-mcp.exe"
        exe.write_text("x")
        with exe.open("rb"), self.assertRaisesRegex(up.UpgradeError, str(os.getpid())):
            up.move_aside({"files": [str(exe)]}, "2")
        self.assertEqual(exe.read_text(), "x")

    def test_a_backup_that_fails_stops_everything(self):
        bad = self.d / "bad.db"
        bad.write_text("not a database " * 100)
        with self.assertRaisesRegex(up.UpgradeError, "Nothing was changed"):
            up.back_up_stores([bad], self.d)

    def test_two_stores_with_one_name_are_both_kept(self):
        stores = []
        for n in "ab":
            (self.d / n).mkdir()
            stores.append(self.d / n / "fornix.db")
            s = MemoryStore(db_path=str(stores[-1]))
            s.store(f"fact {n}")
            s.close()
        out = self.d / "out"
        out.mkdir()
        self.assertEqual(len({p.name for p in up.back_up_stores(stores, out)}), 2)
        self.assertIn(str(stores[1]), (out / "where-they-belong.txt").read_text("utf-8"))

    def test_one_at_a_time(self):
        with up._Lock(self.d):
            with self.assertRaisesRegex(up.UpgradeError, "another upgrade"):
                up._Lock(self.d).__enter__()
            os.utime(self.d / "running.lock", (time.time() - 2 * up.LOCK_STALE,) * 2)
            up._Lock(self.d).__enter__()

    def test_only_the_newest_backups_stay(self):
        for i in range(5):
            (self.d / f"2026120{i + 1}-000000-from-1.0").mkdir()
        (self.d / "mine").mkdir()
        up._prune(self.d)
        self.assertEqual(len(list(self.d.iterdir())), up.KEEP + 1)

    def test_check_changes_nothing_and_errors_are_one_message(self):
        out, err = io.StringIO(), io.StringIO()
        have = {"version": "1.5.0", "root": "/x", "direct": {},
                "files": ["/x/fornixdb-1.5.0.dist-info/RECORD"]}
        with mock.patch.object(up, "installed", return_value=have), \
                mock.patch.object(up, "latest_version", return_value="1.6.0"), \
                mock.patch.object(up, "back_up_stores", side_effect=AssertionError), \
                redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.main(["upgrade", "--check"]), 0)
            self.assertEqual(cli.main(["upgrade", "nonsense"]), 1)
        self.assertIn("FornixDB 1.6.0", out.getvalue())
        self.assertIn("upgrade: no version", err.getvalue())


if __name__ == "__main__":
    unittest.main()
