"""The background sync timer: launchd / Task Scheduler / crontab, driven
through a fake `run` so no test touches the real system timer."""
import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import io
import os
import plistlib
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from fornixdb import sync as sy
from fornixdb import timer as tm
from fornixdb.core import MemoryStore


class FakeSystem:
    """Just enough launchctl, schtasks and crontab to keep state."""

    def __init__(self):
        self.loaded = set()
        self.tasks = {}
        self.cron = ""
        self.calls = []
        self.fail = False

    def __call__(self, cmd, capture_output=False, text=False, input=None, **kw):
        self.calls.append(cmd)
        self.kw = getattr(self, "kw", []) + [(cmd[0], kw)]
        ok = subprocess.CompletedProcess(cmd, 0, "", "")
        bad = subprocess.CompletedProcess(cmd, 1, "", "no")
        if self.fail:
            return bad
        tool = cmd[0]
        if tool == "launchctl":
            if cmd[1] == "bootstrap":
                self.loaded.add(cmd[3])
                return ok
            if cmd[1] == "bootout":
                self.loaded.discard(cmd[3])
                return ok
            if cmd[1] == "print":
                label = cmd[2].split("/")[-1]
                return ok if any(p.endswith(label + ".plist") for p in self.loaded) else bad
        if tool == "schtasks":
            name = cmd[cmd.index("/TN") + 1]
            if cmd[1] == "/Create":
                self.tasks[name] = Path(cmd[cmd.index("/XML") + 1]).read_text(encoding="utf-16")
                return ok
            if cmd[1] == "/Query":
                return ok if name in self.tasks else bad
            if cmd[1] == "/Delete":
                return ok if self.tasks.pop(name, None) else bad
        if tool == "crontab":
            if cmd[1] == "-l":
                return subprocess.CompletedProcess(cmd, 0 if self.cron else 1, self.cron, "")
            self.cron = input
            return ok
        return bad


class TimerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.d / "home"),
                                                "FORNIXDB_HOME": str(self.d / "fx"),
                                                "FORNIXDB_TIMER": ""})
        self.env.start()
        (self.d / "home").mkdir()
        self.db = self.d / "fornix.db"
        self.store = MemoryStore(db_path=str(self.db))
        self.sys = FakeSystem()

    def tearDown(self):
        self.store.close()
        self.env.stop()
        self.tmp.cleanup()

    def syncs(self):
        sy.save(self.db, "https://memory.example.com", "tok", mode="push")


class TestEachSystem(TimerCase):
    def roundtrip(self, platform):
        with mock.patch.object(tm, "_platform", return_value=platform):
            self.assertIsNone(tm.installed(self.db, self.sys))
            tm.install(self.db, self.sys)
            self.assertEqual(tm.installed(self.db, self.sys), tm.command(self.db))
            tm.install(self.db, self.sys)                  # again: still one
            self.assertEqual(tm.installed(self.db, self.sys), tm.command(self.db))
            self.assertTrue(tm.remove(self.db, self.sys))
            self.assertIsNone(tm.installed(self.db, self.sys))
            self.assertFalse(tm.remove(self.db, self.sys))

    def test_launchd(self):
        self.roundtrip("launchd")

    def test_launchd_agent_runs_a_quiet_sync_every_ten_minutes(self):
        with mock.patch.object(tm, "_platform", return_value="launchd"):
            tm.install(self.db, self.sys)
        body = plistlib.loads(tm._plist_path(self.db).read_bytes())
        self.assertEqual(body["StartInterval"], 600)
        args = body["ProgramArguments"]
        self.assertEqual(args[args.index("sync"):args.index("sync") + 2], ["sync", "--quiet"])
        self.assertIn(str(self.db.resolve()), body["ProgramArguments"])

    def test_schtasks(self):
        self.roundtrip("schtasks")

    def test_schtasks_never_opens_a_window(self):
        with mock.patch.object(tm, "NO_WINDOW", 0x8000000):
            self.roundtrip("schtasks")
        kws = [kw for tool, kw in self.sys.kw if tool == "schtasks"]
        self.assertTrue(kws)
        self.assertEqual({kw.get("creationflags") for kw in kws}, {0x8000000})

    def test_task_is_hidden_and_never_runs_twice_at_once(self):
        x = tm.task_xml(self.d / "a & b" / "fornix.db")     # a path XML must escape
        self.assertIn("<Hidden>true</Hidden>", x)
        self.assertIn("<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>", x)
        self.assertIn("PT10M", x)
        self.assertIn("a &amp; b", x)

    def test_cron(self):
        self.sys.cron = "0 1 * * * backup-things\n"
        self.roundtrip("cron")
        self.assertEqual(self.sys.cron, "0 1 * * * backup-things\n")   # theirs untouched

    def test_two_stores_get_two_timers(self):
        other = self.d / "other.db"
        self.assertNotEqual(tm.label(self.db), tm.label(other))
        with mock.patch.object(tm, "_platform", return_value="cron"):
            tm.install(self.db, self.sys)
            tm.install(other, self.sys)
            self.assertIsNotNone(tm.installed(self.db, self.sys))
            tm.remove(other, self.sys)
            self.assertIsNotNone(tm.installed(self.db, self.sys))


class TestEnsure(TimerCase):
    def ensure(self):
        with mock.patch.object(tm, "_platform", return_value="cron"):
            return tm.ensure(self.db, self.store.conn, self.sys)

    def test_only_a_store_that_syncs_gets_one(self):
        self.assertIsNone(self.ensure())
        self.assertEqual(self.sys.calls, [])
        self.syncs()
        self.assertIn("every 10 minutes", self.ensure())
        self.assertIsNone(self.ensure())                   # already right: quiet

    def test_a_stale_command_is_rewritten(self):
        self.syncs()
        self.ensure()
        with mock.patch.object(tm, "_interpreter", return_value="/new/venv/python"):
            self.assertIsNotNone(self.ensure())
            with mock.patch.object(tm, "_platform", return_value="cron"):
                self.assertEqual(tm.installed(self.db, self.sys)[0], "/new/venv/python")

    def test_off_stays_off(self):
        self.syncs()
        tm.set_off(self.store.conn, True)
        self.assertIsNone(self.ensure())
        tm.set_off(self.store.conn, False)
        self.assertIsNotNone(self.ensure())

    def test_the_environment_can_forbid_it(self):
        self.syncs()
        with mock.patch.dict(os.environ, {"FORNIXDB_TIMER": "off"}):
            self.assertIsNone(self.ensure())
        self.assertEqual(self.sys.calls, [])

    def test_a_failure_is_reported_not_raised(self):
        self.syncs()
        self.sys.fail = True
        self.assertIn("could not set up", self.ensure())


class TestCli(TimerCase):
    def cli(self, *argv):
        from fornixdb.cli import main
        out, err = io.StringIO(), io.StringIO()
        real_run = subprocess.run
        fake = self.sys

        def run(cmd, *a, **kw):            # the timer's tools go to the fake
            if cmd and cmd[0] in ("launchctl", "schtasks", "crontab"):
                return fake(cmd, *a, **kw)
            return real_run(cmd, *a, **kw)
        with redirect_stdout(out), redirect_stderr(err), \
                mock.patch.object(tm, "_platform", return_value="cron"), \
                mock.patch.object(tm.subprocess, "run", side_effect=run), \
                mock.patch("fornixdb.timer.install",
                           side_effect=lambda p, run=None: tm._cron_install(p, fake)), \
                mock.patch("fornixdb.timer.installed",
                           side_effect=lambda p, run=None: tm._cron_installed(p, fake)), \
                mock.patch("fornixdb.timer.remove",
                           side_effect=lambda p, run=None: tm._cron_remove(p, fake)):
            rc = main(["--db", str(self.db), "--no-shared", "sync", *argv])
        return rc, out.getvalue() + err.getvalue()

    def test_timer_on_off_status(self):
        rc, text = self.cli("timer")
        self.assertEqual(rc, 2)                             # doesn't sync yet
        self.syncs()
        rc, text = self.cli("timer", "on")
        self.assertIn("every 10 minutes", text)
        self.assertIn("fornixdb-sync", self.sys.cron)
        rc, text = self.cli("timer", "status")
        self.assertIn("background timer: on", text)
        rc, text = self.cli("timer", "off")
        self.assertIn("stays off", text)
        self.assertNotIn("fornixdb-sync", self.sys.cron)
        rc, text = self.cli("status")
        self.assertIn("background timer: off", text)
        rc, text = self.cli("timer", "on")
        self.assertIn("fornixdb-sync", self.sys.cron)
        rc, text = self.cli("off")                          # stop syncing: timer goes
        self.assertNotIn("fornixdb-sync", self.sys.cron)

    def test_a_timer_word_without_timer_is_refused(self):
        self.syncs()
        rc, text = self.cli("now", "off")
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()


class TestTimerCarriesTheConfig(TimerCase):
    """A system timer starts with no shell environment: a sync config moved by
    FORNIXDB_HOME must still be found by the timer's run."""

    def test_moved_home_travels_on_the_command(self):
        cmd = tm.command(self.db)
        self.assertEqual(cmd[cmd.index("--config") + 1],
                         str((self.d / "fx" / "sync.json").resolve()))

    def test_default_home_adds_nothing(self):
        with mock.patch.dict(os.environ, {"FORNIXDB_HOME": "", "FORNIXDB_SYNC_CONFIG": ""}):
            self.assertNotIn("--config", tm.command(self.db))

    def test_the_timers_command_finds_the_store_without_the_environment(self):
        sy.save(self.db, "http://127.0.0.1:9", "not-a-real-token", mode="push")
        cmd = tm.command(self.db)
        env = {k: v for k, v in os.environ.items()
               if k not in ("FORNIXDB_HOME", "FORNIXDB_SYNC_CONFIG")}
        env["FORNIXDB_BACKGROUND_SYNC"] = "off"
        r = subprocess.run([__import__("sys").executable] + cmd[1:], env=env,
                           capture_output=True, text=True, timeout=60)
        # it reached the sync (dead address: exit 1 and an error recorded), not
        # "does not sync" (exit 2)
        self.assertEqual(r.returncode, 1, r.stderr)
        with MemoryStore(db_path=str(self.db)) as st:
            self.assertTrue(sy.status(st.conn, self.db)["last_error"])


class TestTimerCarriesTheRegistry(TimerCase):
    """A registry moved by FORNIXDB_REGISTRY must travel on the timer's command,
    and the run must register the store THERE, not in the default registry."""

    def test_moved_registry_travels_on_the_command(self):
        reg = self.d / "elsewhere" / "stores.json"
        with mock.patch.dict(os.environ, {"FORNIXDB_REGISTRY": str(reg)}):
            cmd = tm.command(self.db)
        self.assertEqual(cmd[cmd.index("--registry") + 1], str(reg.resolve()))

    def test_registry_off_travels_too(self):
        with mock.patch.dict(os.environ, {"FORNIXDB_REGISTRY": "off"}):
            cmd = tm.command(self.db)
        self.assertEqual(cmd[cmd.index("--registry") + 1], "off")

    def test_default_registry_adds_nothing(self):
        for raw in ("", "~/.fornixdb/fornix-stores.json"):
            with mock.patch.dict(os.environ, {"FORNIXDB_REGISTRY": raw}):
                self.assertNotIn("--registry", tm.command(self.db))

    def test_the_run_registers_in_the_moved_registry_only(self):
        import json
        import tempfile as _tf
        from fornixdb import cli
        reg = self.d / "moved" / "stores.json"
        default_reg = self.d / "default" / "fornix-stores.json"
        # the store lives in a temp dir, which registration skips; point the
        # skip elsewhere so this run registers for real
        with mock.patch.object(_tf, "gettempdir", return_value=str(self.d / "not-tmp")), \
             mock.patch.dict(os.environ, {"FORNIXDB_REGISTRY": str(default_reg),
                                          "FORNIXDB_BACKGROUND_SYNC": "off"}):
            rc = cli.main(["--db", str(self.db), "--no-shared", "sync", "status",
                           "--registry", str(reg)])
        self.assertEqual(rc, 0)
        self.assertIn(str(self.db.resolve()), json.loads(reg.read_text()))
        self.assertFalse(default_reg.exists())
