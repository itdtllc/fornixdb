"""Loop 2 of the capability registry: what should be running, who is using
whom, who started what. The registry starts, stops and sends nothing; these
tests check what it works out and what it refuses."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import capability as cap
from fornixdb import registry_run as rr
from fornixdb.cli import main as cli_main
from fornixdb.core import MemoryStore

T = 1_800_000_000.0
MIN = 60


class RunCase(unittest.TestCase):
    comp = "laptop"

    def setUp(self):
        # cleanups run last first: a test's own connections, the store, then the
        # folder (Windows can't delete a file that is still open)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "reg.db"
        self.store = MemoryStore(db_path=self.path)
        self.addCleanup(self.store.close)
        self.conn = self.store.conn
        self.work = Path(self.dir.name) / "work"
        for f in ("notes", "photos", "ops", "report", "other"):
            (self.work / f).mkdir(parents=True)

    def member(self, name, folder=None, *, comp=None, admit=True, **kw):
        kw.setdefault("start_how", f"open a terminal in ~/work/{folder or name} and run agent")
        kw.setdefault("stop_how", "type /exit in its window")
        cap.add(self.conn, name, purpose=kw.pop("purpose", f"the {name} session"), by="tester",
                location=[f"computer={comp or self.comp}",
                          f"folder={self.work / (folder or name)}"], **kw)
        if admit:
            cap.confirm(self.conn, name)
        return cap.get(self.conn, name)

    def facts(self, folder, comp=None):
        return {"computer": comp or self.comp, "folder": str(self.work / folder)}

    def up(self, folder, sid, at):
        return cap.beat(self.conn, self.facts(folder), sid, now=at)

    def down(self, sid, at):
        cap.end(self.conn, sid, now=at)

    def st(self, name, at, here=None):
        v = rr.View(self.conn, here or self.comp, at)
        return rr.status(v, v.by_name[name])

    def wanted(self, at, here=None):
        return rr.wanted(self.conn, here or self.comp, now=at)

    def names(self, res, key):
        return [i["name"] for i in res[key]]

    def cli(self, *words, tty=False, answers=()):
        out, err = io.StringIO(), io.StringIO()
        stdin = io.StringIO("")
        stdin.isatty = lambda: tty
        out.isatty = lambda: tty
        with mock.patch("sys.stdin", stdin), mock.patch("sys.stdout", out), \
                mock.patch("sys.stderr", err), \
                mock.patch("builtins.input", side_effect=list(answers)), \
                mock.patch("fornixdb.capability.this_computer", return_value=self.comp):
            rc = cli_main(["--db", str(self.path), "--no-shared", "registry", *words])
        return rc, out.getvalue(), err.getvalue()


class MigrationTest(RunCase):
    def test_loop1_registry_gains_columns_and_keeps_rows(self):
        with self.conn:
            for stmt in cap._SCHEMA:
                self.conn.execute(stmt)
            self.conn.execute(
                "INSERT INTO reg_provider(name, purpose, created_at, updated_at) "
                "VALUES ('old', 'an older member', 1.0, 1.0)")
        # loop 1 step A, as an older FornixDB leaves it: no loop 2 columns yet
        with self.conn:
            for c, decl in cap._COLUMNS_A:
                self.conn.execute(f"ALTER TABLE reg_provider ADD COLUMN {c} {decl}")
            for stmt in cap._SCHEMA_A:
                self.conn.execute(stmt)
            self.conn.execute("UPDATE reg_provider SET uid = 'a' || hex(randomblob(15)), "
                              "super = name")
        self.assertFalse(cap._upgraded(self.conn))
        p = cap.get(self.conn, "old")
        self.assertEqual((p["purpose"], p["keeper"], p["lifts"], p["held_at"]),
                         ("an older member", 0, 0, None))
        before = [tuple(r) for r in self.conn.execute("SELECT * FROM reg_provider")]
        schema = [tuple(r) for r in self.conn.execute("SELECT name, sql FROM sqlite_master")]
        cap.ensure(self.conn)
        self.assertEqual(before, [tuple(r) for r in self.conn.execute(
            "SELECT * FROM reg_provider")])
        self.assertEqual(schema, [tuple(r) for r in self.conn.execute(
            "SELECT name, sql FROM sqlite_master")])
        for t in ("reg_use", "reg_run"):
            self.assertTrue(cap._has_table(self.conn, t))

    def test_an_older_writers_insert_still_works(self):
        self.member("notes", run="always")
        with self.conn:                     # what loop 1's `add` runs, no loop 2 column
            self.conn.execute(
                "INSERT INTO reg_provider(name, uid, super, created_by, created_at, "
                "updated_at) VALUES ('older', ?, 'older', 'x', 1.0, 1.0)", ("b" * 32,))
        p = cap.get(self.conn, "older")
        self.assertEqual((p["keeper"], p["lifts"], p["held_at"]), (0, 0, None))

    def test_the_first_loop_2_build_gains_the_hosted_column(self):
        self.member("notes", run="on-demand")
        rr.use(self.conn, "notes", by="r", now=T)
        with self.conn:
            self.conn.execute("ALTER TABLE reg_use DROP COLUMN hosted")
        rr.use(self.conn, "notes", by="r", now=T + 1)
        self.assertEqual(self.conn.execute("SELECT by, renewed, hosted FROM reg_use").fetchone()[:],
                         ("r", T + 1, 0))

    def test_several_processes_upgrading_at_once(self):
        for i in range(8):
            path = Path(self.dir.name) / f"old{i}.db"
            c = sqlite3.connect(str(path))
            c.execute("PRAGMA journal_mode=WAL")
            with c:
                for s in cap._SCHEMA:
                    c.execute(s)
                for col, decl in cap._COLUMNS_A:
                    c.execute(f"ALTER TABLE reg_provider ADD COLUMN {col} {decl}")
                for s in cap._SCHEMA_A:
                    c.execute(s)
            c.close()
            barrier, errors = threading.Barrier(4), []

            def go():
                k = sqlite3.connect(str(path), timeout=10)
                k.row_factory = sqlite3.Row
                barrier.wait()
                try:
                    cap.ensure(k)
                except Exception as e:
                    errors.append(repr(e))
                finally:
                    k.close()
            ts = [threading.Thread(target=go) for _ in range(4)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            self.assertEqual(errors, [])
            c = sqlite3.connect(str(path))
            cols = [r[1] for r in c.execute("PRAGMA table_info(reg_provider)")]
            c.close()
            self.assertEqual(len(cols), len(set(cols)))
            self.assertTrue({x for x, _ in cap._COLUMNS_B} <= set(cols))


class GuardedFieldsTest(RunCase):
    def test_admitted_start_line_and_run_wait_for_the_owner(self):
        self.member("notes", run="on-demand")
        for f in ({"start_how": "rm -rf ~"}, {"stop_how": "x"}, {"run": "always"},
                  {"keeper": "yes"}):
            p = cap.set_fields(self.conn, "notes", by="an agent", **f)
            self.assertIsNotNone(p["pending_proposed"], f)
        p = cap.get(self.conn, "notes")
        self.assertEqual((p["run"], p["keeper"]), ("on-demand", 0))
        self.assertNotEqual(p["start_how"], "rm -rf ~")
        self.assertEqual(set(p["pending"]["changes"]),
                         {"start_how", "stop_how", "run", "keeper"})
        cap.confirm(self.conn, "notes")
        p = cap.get(self.conn, "notes")
        self.assertEqual((p["run"], p["keeper"], p["start_how"]), ("always", 1, "rm -rf ~"))

    def test_proposed_changes_freely(self):
        self.member("notes", admit=False)
        p = cap.set_fields(self.conn, "notes", by="an agent", run="always", keeper="yes")
        self.assertIsNone(p["pending_proposed"])
        self.assertEqual((p["run"], p["keeper"]), ("always", 1))

    def test_one_keeper_per_computer(self):
        self.member("ops", keeper="yes")
        with self.assertRaises(cap.RegistryError) as e:
            self.member("other", keeper="yes")
        self.assertIn("ops already keeps the members on laptop", str(e.exception))
        self.member("far", comp="desk", keeper="yes")       # another computer: fine
        with self.assertRaises(cap.RegistryError):
            cap.add(self.conn, "nowhere", purpose="x", keeper="yes")

    def test_the_one_member_admission_screen_shows_a_proposed_keeper(self):
        self.member("ops", admit=False, keeper="yes")
        self.assertIn("  keeper: starts and restarts the members on laptop",
                      cap.show_lines(cap.get(self.conn, "ops")))

    def test_a_second_keeper_is_refused_at_admission(self):
        self.member("ops", keeper="yes")
        self.member("other", admit=False)
        with self.conn:                     # as one that arrived another way
            self.conn.execute("UPDATE reg_provider SET keeper = 1 WHERE name = 'other'")
        with self.assertRaises(cap.RegistryError) as e:
            cap.confirm(self.conn, "other")
        self.assertIn("ops already keeps", str(e.exception))
        self.assertEqual(cap.get(self.conn, "other")["status"], "proposed")
        cap.confirm(self.conn, "ops")       # the proposal never blocks the admitted one

    def test_here_tells_a_keeper_its_duty(self):
        self.member("ops", keeper="yes")
        self.up("ops", "k1", T)
        res = cap.here(self.conn, self.facts("ops"), "k1")
        self.assertIn("  you keep laptop's members running: `registry wanted`",
                      cap.here_lines(res))

    def test_admission_screen_shows_keeper_and_runs(self):
        self.member("ops", keeper="yes", run="always", admit=False)
        text = "\n".join(cap.admit_all_lines(cap.admit_all_plan(self.conn)))
        self.assertIn("runs: always", text)
        self.assertIn("keeper: starts and restarts the members on laptop", text)


class WantedTest(RunCase):
    def setUp(self):
        super().setUp()
        self.member("ops", keeper="yes", run="always")
        self.up("ops", "k1", T)

    def test_always_down_is_on_the_keepers_list(self):
        self.member("notes", run="always")
        res = self.wanted(T + MIN)
        self.assertEqual(res["keeper"], "ops")
        self.assertTrue(res["keeper_up"])
        self.assertEqual(self.names(res, "start"), ["notes"])
        self.assertIn("type /exit", res["start"][0]["stop"])
        text = "\n".join(rr.wanted_lines(res, "ops"))
        self.assertIn("laptop: kept by ops (this session)", text)
        self.assertIn("start: open a terminal in ~/work/notes", text)

    def test_on_demand_with_nobody_using_it_is_not_wanted(self):
        self.member("photos", run="on-demand")
        res = self.wanted(T + MIN)
        self.assertEqual(res["start"], [])
        self.assertEqual(self.st("photos", T + MIN)["kind"], "down")

    def test_up_member_is_not_on_the_start_list(self):
        self.member("notes", run="always")
        self.up("notes", "s1", T)
        self.assertEqual(self.wanted(T + MIN)["start"], [])
        self.assertEqual(self.st("notes", T + MIN)["kind"], "up")

    def test_proposed_member_is_never_wanted(self):
        self.member("notes", run="always", admit=False)
        self.assertEqual(self.wanted(T + MIN)["start"], [])

    def test_member_on_another_computer_is_not_this_keepers(self):
        self.member("far", comp="desk", run="always")
        self.assertEqual(self.wanted(T + MIN)["start"], [])

    def test_not_now_keeps_it_listed_and_says_so(self):
        self.member("notes", run="always")
        rr.not_now(self.conn, "notes", by="ops", why="too hot", here=self.comp)
        res = self.wanted(T + MIN)
        self.assertEqual(self.names(res, "start"), ["notes"])
        self.assertEqual(res["start"][0]["not_now"]["why"], "too hot")
        self.assertIn("said not now", res["start"][0]["clause"])

    def test_quiet_member_says_check_before_starting(self):
        self.member("notes", run="always")
        self.up("notes", "s1", T)
        later = T + cap.SILENT_AFTER + 10
        self.up("ops", "k1", later)
        res = self.wanted(later)
        self.assertEqual(self.names(res, "start"), ["notes"])
        self.assertTrue(res["start"][0]["check_first"])
        self.assertIn("check before starting", res["start"][0]["clause"])


class StartingTest(RunCase):
    def setUp(self):
        super().setUp()
        self.member("notes", run="always")

    def test_refusals(self):
        self.member("draft", run="always", admit=False)
        self.member("nostart", run="always", start_how="")
        self.member("far", comp="desk", run="always")
        self.member("ondemand", run="on-demand")
        for name, says in (("draft", "not admitted"), ("nostart", "no start line"),
                           ("far", "lives on desk"), ("ondemand", "nobody asked for")):
            with self.assertRaises(cap.RegistryError) as e:
                rr.starting(self.conn, name, by="ops", here=self.comp, now=T)
            self.assertIn(says, str(e.exception), name)
        self.up("notes", "s1", T)
        with self.assertRaises(cap.RegistryError) as e:
            rr.starting(self.conn, "notes", by="ops", here=self.comp, now=T + 1)
        self.assertIn("is up", str(e.exception))

    def test_claim_holds_for_five_minutes(self):
        res = rr.starting(self.conn, "notes", by="ops", here=self.comp, now=T)
        self.assertEqual((res["name"], res["for"]), ("notes", "always"))
        with self.assertRaises(cap.RegistryError) as e:
            rr.starting(self.conn, "notes", by="someone", here=self.comp, now=T + 2 * MIN)
        self.assertIn("being started by ops", str(e.exception))
        self.assertEqual(self.st("notes", T + 2 * MIN)["kind"], "being-started")
        self.assertEqual(self.names(self.wanted(T + 2 * MIN), "being_started"), ["notes"])

    def test_the_second_starter_waits_for_the_firsts_write(self):
        def conn():
            c = sqlite3.connect(str(self.path), timeout=10, check_same_thread=False)
            c.row_factory = sqlite3.Row
            self.addCleanup(c.close)
            return c
        checked, go_on, results = threading.Event(), threading.Event(), {}
        record = rr._record_run

        def slow(c, p, what, by, *a):
            if by == "a":                   # every bound checked, nothing written yet
                checked.set()
                go_on.wait(10)
            record(c, p, what, by, *a)

        def go(c, who):
            try:
                rr.starting(c, "notes", by=who, here=self.comp, now=T)
                results[who] = "won"
            except cap.RegistryError as e:
                results[who] = str(e)
        with mock.patch.object(rr, "_record_run", slow):
            a = threading.Thread(target=go, args=(conn(), "a"))
            b = threading.Thread(target=go, args=(conn(), "b"))
            a.start()
            self.assertTrue(checked.wait(10))
            b.start()
            b.join(0.3)
            waited = b.is_alive()
            go_on.set()
            a.join()
            b.join()
        self.assertTrue(waited, results)
        self.assertEqual(results["a"], "won")
        self.assertIn("being started by a", results["b"])

    def test_a_quiet_member_is_claimed_too(self):
        self.up("notes", "s1", T)
        t = T + 2 * 86400
        self.assertEqual(self.st("notes", t)["kind"], "quiet")
        rr.starting(self.conn, "notes", by="a", here=self.comp, now=t)
        with self.assertRaises(cap.RegistryError) as e:
            rr.starting(self.conn, "notes", by="b", here=self.comp, now=t + 5)
        self.assertIn("being started by a", str(e.exception))

    def test_two_starters_at_once_one_wins(self):
        other = sqlite3.connect(str(self.path), timeout=10)
        other.row_factory = sqlite3.Row
        results, barrier = [], threading.Barrier(2)

        def go(c, who):
            barrier.wait()
            try:
                rr.starting(c, "notes", by=who, here=self.comp, now=T)
                results.append("won")
            except cap.RegistryError:
                results.append("refused")
        mine = sqlite3.connect(str(self.path), timeout=10, check_same_thread=False)
        mine.row_factory = sqlite3.Row
        ts = [threading.Thread(target=go, args=(mine, "a")),
              threading.Thread(target=go, args=(other, "b"))]
        other.close()
        other = sqlite3.connect(str(self.path), timeout=10, check_same_thread=False)
        other.row_factory = sqlite3.Row
        ts[1] = threading.Thread(target=go, args=(other, "b"))
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        mine.close()
        other.close()
        self.assertEqual(sorted(results), ["refused", "won"])
        n = self.conn.execute("SELECT COUNT(*) FROM reg_run WHERE what = 'starting'"
                              ).fetchone()[0]
        self.assertEqual(n, 1)

    def test_runs_kept_per_member(self):
        for i in range(rr.RUNS_KEPT + 5):
            rr.not_now(self.conn, "notes", by="ops", why=f"n{i}", here=self.comp)
        n = self.conn.execute("SELECT COUNT(*) FROM reg_run").fetchone()[0]
        self.assertEqual(n, rr.RUNS_KEPT)

    def test_no_ip_address_in_a_reason_that_will_be_sent(self):
        rr.not_now(self.conn, "notes", by="ops", why="see 192.168.1.20", here=self.comp)
        with mock.patch("fornixdb.registry_sync.mirror_of", return_value="https://x"), \
                self.assertRaises(cap.RegistryError):
            rr.not_now(self.conn, "notes", by="ops", why="see 192.168.1.20", here=self.comp)

    def test_not_now_needs_a_reason_and_its_own_computer(self):
        with self.assertRaises(cap.RegistryError):
            rr.not_now(self.conn, "notes", by="ops", why="", here=self.comp)
        with self.assertRaises(cap.RegistryError):
            rr.not_now(self.conn, "notes", by="ops", why="hot", here="desk")


class GiveUpTest(RunCase):
    def setUp(self):
        super().setUp()
        self.member("notes", run="always")

    def restart(self, at, alive_for):
        rr.starting(self.conn, "notes", by="ops", here=self.comp, now=at)
        self.up("notes", f"s{at}", at + 30)
        self.down(f"s{at}", at + 30 + alive_for)

    def test_down_again_at_9_minutes_gives_up(self):
        self.restart(T, 9 * MIN - 30)
        s = self.st("notes", T + 10 * MIN)
        self.assertEqual(s["kind"], "gave-up")
        self.assertIn("gave up", s["clause"])
        self.assertEqual(self.names(self.wanted(T + 10 * MIN), "leave_down"), ["notes"])
        self.assertEqual(self.wanted(T + 10 * MIN)["start"], [])
        with self.assertRaises(cap.RegistryError) as e:
            rr.starting(self.conn, "notes", by="ops", here=self.comp, now=T + 11 * MIN)
        self.assertIn("the owner lifts it", str(e.exception))

    def test_down_again_at_11_minutes_does_not(self):
        self.restart(T, 11 * MIN)
        s = self.st("notes", T + 12 * MIN)
        self.assertEqual(s["kind"], "start")

    def test_never_came_up_within_five_minutes(self):
        rr.starting(self.conn, "notes", by="ops", here=self.comp, now=T)
        self.assertEqual(self.st("notes", T + 4 * MIN)["kind"], "being-started")
        self.assertEqual(self.st("notes", T + 6 * MIN)["kind"], "gave-up")
        self.assertIn("never came up", self.st("notes", T + 6 * MIN)["clause"])

    def test_holds_a_day_later_and_a_lift_clears_it(self):
        self.restart(T, 2 * MIN)
        self.assertEqual(self.st("notes", T + 86400)["kind"], "gave-up")
        rr.lift(self.conn, "notes", by="owner")
        self.assertEqual(self.st("notes", T + 86400)["kind"], "start")
        rr.starting(self.conn, "notes", by="ops", here=self.comp, now=T + 86400)

    def test_not_now_never_causes_give_up(self):
        for i in range(5):
            rr.not_now(self.conn, "notes", by="ops", why="hot", here=self.comp)
        self.assertEqual(self.st("notes", T + 86400)["kind"], "start")

    def test_no_number_of_not_nows_lifts_it(self):
        self.restart(T, 90)
        for i in range(25):
            with mock.patch("time.time", return_value=T + 700 + i):
                rr.not_now(self.conn, "notes", by="x", why="y", here=self.comp)
        self.assertEqual(self.st("notes", T + 800)["kind"], "gave-up")
        with self.assertRaises(cap.RegistryError):
            rr.starting(self.conn, "notes", by="x", here=self.comp, now=T + 800)

    def test_a_start_line_that_resumes_the_same_session_came_up(self):
        self.up("notes", "s1", T)
        self.down("s1", T + 3600)
        at = T + 4000
        rr.starting(self.conn, "notes", by="ops", here=self.comp, now=at)
        self.up("notes", "s1", at + 30)
        self.up("notes", "s1", at + 5 * 3600)
        self.down("s1", at + 5 * 3600 + 10)
        self.assertEqual(self.st("notes", at + 6 * 3600)["kind"], "start")
        # and one that dies soon after still gives up
        at += 6 * 3600
        rr.starting(self.conn, "notes", by="ops", here=self.comp, now=at)
        self.up("notes", "s1", at + 30)
        self.down("s1", at + 90)
        self.assertEqual(self.st("notes", at + 100)["kind"], "gave-up")

    def test_a_session_dead_before_the_start_is_not_that_start(self):
        self.up("notes", "s1", T)
        self.down("s1", T + 20)
        rr.starting(self.conn, "notes", by="ops", here=self.comp, now=T + 40)
        self.assertEqual(self.st("notes", T + 45)["kind"], "being-started")

    def test_owner_list_names_it(self):
        self.restart(T, 2 * MIN)
        lines = rr.owner_lines(rr.View(self.conn, self.comp, T + 10 * MIN))
        self.assertTrue(any(x.startswith("notes on laptop gave up") and
                            "`registry start notes` to try again" in x for x in lines), lines)


class StopOnPurposeTest(RunCase):
    def setUp(self):
        super().setUp()
        self.member("ops", keeper="yes", run="always")
        self.up("ops", "k1", T)
        self.member("notes", run="always")

    def test_keeper_leaves_it_down(self):
        rr.hold(self.conn, "notes", by="owner", why="moving its folder")
        res = self.wanted(T + MIN)
        self.assertEqual(res["start"], [])
        self.assertEqual(self.names(res, "leave_down"), ["notes"])
        self.assertIn("stopped on purpose by owner", res["leave_down"][0]["clause"])
        self.assertIn("moving its folder", res["leave_down"][0]["clause"])
        with self.assertRaises(cap.RegistryError):
            rr.starting(self.conn, "notes", by="ops", here=self.comp, now=T + MIN)

    def test_lift_moves_the_counter(self):
        rr.hold(self.conn, "notes", by="owner", why="x")
        p = rr.lift(self.conn, "notes", by="owner")
        self.assertEqual((p["held_at"], p["lifts"]), (None, 1))
        self.assertEqual(self.names(self.wanted(T + MIN), "start"), ["notes"])

    def test_a_second_stop_changes_nothing(self):
        rr.hold(self.conn, "notes", by="owner", why="moving its folder")
        p = rr.hold(self.conn, "notes", by="agent x", why="other")
        self.assertTrue(p["already"])
        self.assertEqual((p["held_by"], p["held_why"]), ("owner", "moving its folder"))
        said = rr.hold_answer(self.conn, "notes", here=self.comp, already=True)[0]
        self.assertIn("already stopped on purpose by owner", said)
        self.assertIn("moving its folder", said)


class UsesTest(RunCase):
    def setUp(self):
        super().setUp()
        self.member("ops", keeper="yes", run="always")
        self.up("ops", "k1", T)
        self.member("photos", run="on-demand")
        self.member("report", run="on-demand")

    def test_use_makes_it_wanted_and_asking_twice_renews(self):
        rid = cap.get(self.conn, "report")["uid"]
        rr.use(self.conn, "photos", by="report session", by_uid=rid, why="sort", now=T)
        rr.use(self.conn, "photos", by="report session", by_uid=rid, now=T + MIN)
        rows = self.conn.execute("SELECT * FROM reg_use").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["renewed"], rows[0]["why"]), (T + MIN, "sort"))
        self.up("report", "r1", T)
        res = self.wanted(T + 2 * MIN)
        self.assertEqual(self.names(res, "start"), ["photos"])
        self.assertIn("asked for by report", res["start"][0]["clause"])
        res = rr.starting(self.conn, "photos", by="ops", here=self.comp, now=T + 2 * MIN)
        self.assertEqual(res["for"], "report")

    def test_release_ends_the_use(self):
        rr.use(self.conn, "photos", by="someone", now=T)
        self.assertTrue(rr.release(self.conn, "photos", by="someone", now=T + MIN))
        self.assertFalse(rr.release(self.conn, "photos", by="someone", now=T + MIN))
        self.assertEqual(self.wanted(T + 2 * MIN)["start"], [])
        lines = rr.release_answer(self.conn, "photos", True, here=self.comp)
        self.assertIn("no one else is using it", lines[1])
        self.assertIn("type /exit in its window", lines[1])

    def test_down_holder_stops_counting_after_30_minutes(self):
        rid = cap.get(self.conn, "report")["uid"]
        self.up("report", "r1", T)
        rr.use(self.conn, "photos", by="report session", by_uid=rid, now=T)
        self.down("r1", T + MIN)
        self.assertEqual(self.st("photos", T + 20 * MIN)["users"], ["report"])
        s = self.st("photos", T + 40 * MIN)
        self.assertEqual(s["users"], [])
        self.assertEqual(len(s["dropped"]), 1)          # shown, never silently dropped
        v = rr.View(self.conn, self.comp, T + 40 * MIN)
        self.assertIn("no longer counts", "\n".join(rr.show_lines(v, v.by_name["photos"])))

    def test_a_use_from_a_computer_silent_for_a_day_lapses(self):
        self.member("chart", run="on-demand")
        far = self.member("far", comp="desk")
        rr.use(self.conn, "chart", by="far", by_uid=far["uid"], now=T)
        day = 86400
        self.assertEqual(self.st("chart", T + day - 60)["kind"], "start")
        self.assertEqual(self.st("chart", T + day + 60)["kind"], "down")
        from fornixdb import registry_sync as rs
        rs._ensure(self.conn)
        with self.conn:                     # heard from since: it counts again
            self.conn.execute("INSERT INTO reg_computer(computer, reported_at) "
                              "VALUES ('desk', ?)", (T + 2 * day,))
            self.conn.execute(
                "INSERT INTO reg_remote_state(computer, uid, session_id, started_at) "
                "VALUES ('desk', ?, 'f1', ?)", (far["uid"], T))
        self.assertEqual(self.st("chart", T + 3 * day - 60)["kind"], "start")
        self.assertEqual(self.st("chart", T + 3 * day + 60)["kind"], "down")
        v = rr.View(self.conn, self.comp, T + 3 * day + 60)
        self.assertTrue(any("no longer counts" in x
                            for x in rr.show_lines(v, v.by_name["chart"])))

    def test_non_member_use_lapses_after_a_day(self):
        rr.use(self.conn, "photos", by="a hosted login", now=T)
        self.assertEqual(self.st("photos", T + 23 * 3600)["users"], ["a hosted login"])
        self.assertEqual(self.st("photos", T + 25 * 3600)["users"], [])

    def test_unused_only_after_30_minutes_and_only_if_started_through_registry(self):
        rr.use(self.conn, "photos", by="someone", now=T)
        rr.starting(self.conn, "photos", by="ops", here=self.comp, now=T)
        self.up("photos", "p1", T + 30)
        self.assertEqual(self.st("photos", T + MIN)["kind"], "used")
        rr.release(self.conn, "photos", by="someone", now=T + 2 * MIN)
        self.assertEqual(self.st("photos", T + 20 * MIN)["kind"], "up")
        s = self.st("photos", T + 40 * MIN)
        self.assertEqual(s["kind"], "unused")
        res = self.wanted(T + 40 * MIN)
        self.assertEqual(self.names(res, "unused"), ["photos"])
        self.assertIn("ask it first", "\n".join(rr.wanted_lines(res)))
        # it says it is still working: not offered for 30 minutes
        rr.not_now(self.conn, "photos", by="ops", why="still working on a batch",
                   here=self.comp)
        v = rr.View(self.conn, self.comp)
        self.assertNotEqual(rr.status(v, v.by_name["photos"])["kind"], "unused")

    def test_still_working_many_times_is_offered_again_later(self):
        self.member("chart", run="on-demand")
        rr.use(self.conn, "chart", by="r", now=T)
        rr.starting(self.conn, "chart", by="ops", here=self.comp, now=T + 10)
        self.up("chart", "p1", T + 40)
        rr.release(self.conn, "chart", by="r", now=T + 100)
        at = T + 100 + 40 * MIN
        for i in range(25):
            with mock.patch("time.time", return_value=at + i * 1800):
                rr.not_now(self.conn, "chart", by="ops", why="working", here=self.comp)
        last = at + 24 * 1800
        self.up("chart", "p1", last + 31 * MIN)
        self.assertEqual(self.st("chart", last + 31 * MIN)["kind"], "unused")

    def test_another_computers_use_of_the_same_name_is_not_mine(self):
        self.member("chart", run="on-demand")
        for by in ("r [desk]", "r [laptop]"):
            rr.use(self.conn, "chart", by=by, now=T)
        self.assertTrue(rr.release(self.conn, "chart", by="r", now=T + 1, here="laptop"))
        self.assertEqual([r[0] for r in self.conn.execute(
            "SELECT by FROM reg_use WHERE ended IS NULL")], ["r [desk]"])
        self.assertFalse(rr.release(self.conn, "chart", by="r", now=T + 2, here="laptop"))

    def test_the_keepers_list_says_why_and_since_when(self):
        self.member("chart", run="on-demand")
        rr.use(self.conn, "chart", by="r", why="sort the new batch", now=T)
        self.member("other", run="always")
        self.up("other", "o1", T)
        self.down("o1", T + MIN)
        got = {i["name"]: i["clause"] for i in self.wanted(T + 2 * MIN)["start"]}
        self.assertIn('asked for by r 2 min ago: "sort the new batch"', got["chart"])
        self.assertIn("always; down since", got["other"])

    def test_started_outside_the_registry_is_never_unused(self):
        self.up("photos", "p1", T)
        s = self.st("photos", T + 5 * 3600)
        self.assertEqual(s["kind"], "outside")
        self.assertEqual(self.wanted(T + 5 * 3600)["unused"], [])

    def test_always_is_never_unused(self):
        self.member("notes", run="always")
        rr.starting(self.conn, "notes", by="ops", here=self.comp, now=T)
        self.up("notes", "n1", T + 30)
        self.assertEqual(self.st("notes", T + 5 * 3600)["kind"], "up")


class NoKeeperTest(RunCase):
    def test_always_member_with_no_keeper_goes_on_the_owners_list(self):
        self.member("notes", run="always")
        lines = rr.owner_lines(rr.View(self.conn, self.comp, T))
        self.assertEqual(lines, ["notes on laptop should always run and is down; "
                                 "nobody keeps laptop"])
        self.assertEqual(rr.brief_line(self.conn, self.comp),
                         "registry: 1 thing waits for the owner: `registry map`")
        text = "\n".join(cap.map_lines(self.conn, self.comp, now=T))
        self.assertTrue(text.split("\n", 1)[1].startswith("For the owner:\n  notes on laptop"), text)
        self.assertIn("laptop (this computer); no keeper:", text)

    def test_keeper_down_is_named_and_not_restarted_by_anyone(self):
        self.member("ops", keeper="yes", run="always")
        self.up("ops", "k1", T)
        self.down("k1", T + MIN)
        self.member("notes", run="always")
        lines = rr.owner_lines(rr.View(self.conn, self.comp, T + 2 * MIN))
        self.assertIn("ops, the keeper of laptop, is down since", lines[0])
        self.assertIn("nothing on laptop is being kept", lines[0])
        self.assertTrue(any("its keeper ops is down" in x for x in lines), lines)
        self.assertFalse(any(x.startswith("ops on laptop should") for x in lines), lines)

    def test_a_keeper_whose_state_is_not_known_is_not_down(self):
        cap.add(self.conn, "watch", purpose="keeps", kind="program", by="t", keeper="yes",
                location=["computer=laptop"])
        cap.confirm(self.conn, "watch")
        self.member("notes", run="always")
        self.assertEqual(rr.owner_lines(rr.View(self.conn, self.comp, T)), [])
        res = self.wanted(T)
        self.assertEqual((res["keeper_state"], res["keeper_up"]), ("unknown", False))
        self.assertEqual(rr.wanted_lines(res)[0], "laptop: kept by watch (its state is not known)")
        said = rr.start_answer(self.conn, "notes", here=self.comp, caller_comp="desk", now=T)
        self.assertIn("watch starts members on laptop", said[1])
        self.assertNotIn("is down", said[1])

    def test_no_start_line_is_the_owners_even_with_a_keeper(self):
        self.member("ops", keeper="yes", run="always")
        self.up("ops", "k1", T)
        self.member("notes", run="always", start_how="")
        self.assertEqual(rr.owner_lines(rr.View(self.conn, self.comp, T + 1)),
                         ["notes on laptop should be running, is down, and has no start line"])

    def test_start_answers(self):
        self.member("photos", run="on-demand")
        rr.use(self.conn, "photos", by="x")
        same = rr.start_answer(self.conn, "photos", here=self.comp, caller_comp=self.comp)
        self.assertIn("nobody keeps laptop. If you can carry out the start line yourself, "
                      "run `registry starting photos`", same[1])
        other = rr.start_answer(self.conn, "photos", here=self.comp, caller_comp="desk")
        self.assertIn("it is on the owner's list. Tell the owner.", other[1])
        self.member("ops", keeper="yes", run="always")
        self.up("ops", "k1", T)
        with mock.patch("time.time", return_value=T + MIN):
            kept = rr.start_answer(self.conn, "photos", here=self.comp, caller_comp="desk")
        self.assertIn("ops starts members on laptop and sees this when it next looks", kept[1])

    def test_nothing_wanted_leaves_the_map_as_loop_1(self):
        self.member("photos", run="on-demand")
        text = "\n".join(cap.map_lines(self.conn, self.comp, now=T))
        self.assertNotIn("For the owner", text)
        self.assertIn("laptop (this computer):", text)
        self.assertNotIn("keeper", text)


class CliTest(RunCase):
    def test_start_is_an_action_only_before_a_name(self):
        self.member("photos", run="on-demand")
        rc, out, _ = self.cli("start", "a", "build")
        self.assertNotIn("listed as using", out)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reg_use").fetchone()[0], 0)
        rc, out, err = self.cli("start", "photos", "sort the new batch")
        self.assertEqual(rc, 0, err)
        self.assertIn("you are listed as using photos", out)
        u = self.conn.execute("SELECT * FROM reg_use").fetchone()
        self.assertEqual(u["why"], "sort the new batch")

    def test_start_refuses_unadmitted_and_no_start_line(self):
        self.member("draft", admit=False)
        rc, _, err = self.cli("start", "draft")
        self.assertEqual(rc, 2)
        self.assertIn("only admitted members are started", err)
        self.member("nostart", start_how="")
        rc, _, err = self.cli("start", "nostart")
        self.assertIn("no start line", err)

    def test_stop_then_start_off_a_terminal_is_refused_with_the_reason(self):
        self.member("notes", run="always")
        rc, out, _ = self.cli("stop", "notes", "moving", "its", "folder")
        self.assertEqual(rc, 0)
        self.assertIn("stopped on purpose", out)
        self.assertIn("stop: type /exit in its window", out)
        rc, out, _ = self.cli("start", "notes")
        self.assertEqual(rc, 1)
        self.assertIn("moving its folder", out)
        self.assertIn("The owner lifts it", out)
        self.assertIsNotNone(cap.get(self.conn, "notes")["held_at"])

    def test_owner_lifts_on_a_terminal(self):
        self.member("notes", run="always")
        self.cli("stop", "notes", "x")
        rc, out, _ = self.cli("start", "notes", tty=True, answers=["no"])
        self.assertEqual(rc, 1)
        self.assertIsNotNone(cap.get(self.conn, "notes")["held_at"])
        rc, out, _ = self.cli("start", "notes", tty=True, answers=["yes"])
        self.assertEqual(rc, 0, out)
        p = cap.get(self.conn, "notes")
        self.assertEqual((p["held_at"], p["lifts"]), (None, 1))
        self.assertEqual(self.conn.execute("SELECT by, by_uid FROM reg_use").fetchone()[:],
                         ("owner", None))
        with mock.patch("fornixdb.tasks.session_id", return_value=None):
            rc, out, _ = self.cli("release", "notes", tty=True)     # the owner's to release
        self.assertIn("released notes", out)

    def test_a_stop_typed_on_a_terminal_is_the_owners(self):
        self.member("notes", run="always")
        with mock.patch("fornixdb.tasks.session_id", return_value=None):
            self.cli("stop", "notes", "moving", tty=True)
        self.assertEqual(cap.get(self.conn, "notes")["held_by"], "owner")

    def test_a_stop_run_by_a_session_is_not_the_owners(self):
        for n, kw in (("notes", {"tty": True}), ("photos", {})):
            self.member(n, run="always")
            with mock.patch("fornixdb.tasks.session_id", return_value="abcd1234ef"):
                self.cli("stop", n, "moving", **kw)
            self.assertIn("session abcd1234", cap.get(self.conn, n)["held_by"])
        self.member("report", run="always")
        with mock.patch("fornixdb.tasks.session_id", return_value=None):
            self.cli("stop", "report", "x")             # no terminal
            self.assertNotEqual(cap.get(self.conn, "report")["held_by"], "owner")

    def test_one_left_down_does_not_say_it_can_be_started(self):
        self.member("notes", run="always")
        self.member("photos", run="on-demand")
        self.cli("stop", "notes", "moving")
        for text in (self.cli("show", "notes")[1], self.cli("map")[1]):
            line = next(x for x in text.splitlines() if "not running" in x
                        and "photos" not in x)
            self.assertNotIn("can be started", line)
        self.assertIn("can be started", self.cli("show", "photos")[1])

    def test_one_that_gave_up_does_not_say_it_can_be_started(self):
        self.member("notes", run="always")
        now = time.time()
        self.up("notes", "s1", now - 400)
        self.down("s1", now - 390)
        rr.starting(self.conn, "notes", by="a", here=self.comp, now=now - 380)
        self.up("notes", "s2", now - 370)
        self.down("s2", now - 300)
        text = self.cli("show", "notes")[1]
        self.assertIn("gave up", text)
        self.assertNotIn("can be started", text)
        self.assertNotIn("can be started", self.cli("map")[1])
        found = self.cli("the notes session")[1]        # the screen an agent decides from
        self.assertIn("notes", found)
        self.assertNotIn("can be started", found)
        self.assertNotIn("start:", found)

    def recs(self, name="photos"):
        return [(r["outcome"], r["request"], r["note"], r["by"])
                for r in cap.records(self.conn, name)]

    def test_release_with_an_outcome_records_what_was_asked(self):
        self.member("photos", run="on-demand")
        _, out, _ = self.cli("--by", "report", "start", "photos", "sort the batch")
        self.assertIn("registry release photos --outcome", out)
        rc, out, err = self.cli("--by", "report", "release", "photos", "--outcome", "Partly",
                                "skipped 12 raw files")
        self.assertEqual(rc, 0, err)
        self.assertIn("released photos; recorded: partly.", out)
        self.assertNotIn("registry record", out)
        want = [("partly", "sort the batch", "skipped 12 raw files", "report")]
        self.assertEqual(self.recs(), want)
        self.assertIn("sort the batch (by report); skipped 12 raw files",
                      self.cli("show", "photos")[1])
        # sent again: nothing to release, so nothing more is recorded
        _, out, _ = self.cli("--by", "report", "release", "photos", "--outcome", "done")
        self.assertIn("the outcome was not recorded", out)
        self.assertEqual(self.recs(), want)

    def test_an_outcome_never_uses_someone_elses_use(self):
        self.member("photos", run="on-demand")
        self.cli("--by", "report", "start", "photos", "sort the batch")
        self.cli("--by", "other", "release", "photos", "--outcome", "failed")
        self.assertEqual(self.recs(), [])

    def test_a_bad_outcome_or_note_releases_nothing(self):
        self.member("photos", run="on-demand")
        self.cli("--by", "report", "start", "photos", "sort the batch")
        for bad in (("--outcome", "great"),
                    ("--outcome", "done", "key AKIAIOSFODNN7EXAMPLE")):
            rc, _, err = self.cli("--by", "report", "release", "photos", *bad)
            self.assertNotEqual(rc, 0)
            self.assertIn("registry:", err)
        self.assertEqual(self.recs(), [])
        self.assertIsNone(self.conn.execute("SELECT ended FROM reg_use").fetchone()[0])

    def test_a_release_without_an_outcome_says_how_to_record_one(self):
        self.member("photos", run="on-demand")
        self.cli("start", "photos")
        _, out, _ = self.cli("release", "photos", "it", "went", "well")
        self.assertIn("released photos.", out)
        self.assertIn("your note was not kept: it needs an outcome", out)
        self.assertEqual(self.recs(), [])

    def test_an_outcome_said_without_the_flag_counts(self):
        self.member("photos", run="on-demand")
        self.cli("start", "photos", "sort")
        _, out, _ = self.cli("release", "photos", "partly", "skipped 12")
        self.assertIn("recorded: partly", out)
        self.assertEqual(self.recs()[0][:3], ("partly", "sort", "skipped 12"))

    def test_what_needs_an_outcome_is_not_dropped(self):
        self.member("photos", run="on-demand")
        self.cli("start", "photos", "sort")
        rc, _, err = self.cli("release", "photos", "--rule-cited")
        self.assertEqual(rc, 2)
        self.assertIn("was not released", err)
        self.assertIsNone(self.conn.execute("SELECT ended FROM reg_use").fetchone()[0])

    def test_of_two_uses_the_one_asked_for_last_says_what_was_asked(self):
        self.member("photos", run="on-demand")
        rr.use(self.conn, "photos", by="r", why="first")
        uid = cap.get(self.conn, "photos")["uid"]
        self.conn.execute("INSERT INTO reg_use(uid, by, why, began, renewed) "
                          "VALUES (?, 'r [laptop]', 'older', 1, 1)", (uid,))
        self.conn.commit()
        c = rr.outcome_change(self.conn, "photos", "done", by="r", here=self.comp)
        self.assertEqual(c["request"], "first")

    def test_a_use_with_no_reason_still_records(self):
        self.member("photos", run="on-demand")
        self.cli("start", "photos")
        self.cli("release", "photos", "--outcome", "done")
        self.assertEqual(self.recs()[0][:3], ("done", "(what for was not said)", None))

    def test_the_owners_release_records_as_the_owner(self):
        self.member("photos", run="on-demand")
        rr.use(self.conn, "photos", by="owner", why="sort")
        with mock.patch("fornixdb.tasks.session_id", return_value=None):
            self.cli("release", "photos", "--outcome", "done", tty=True)
        self.assertEqual(self.recs(), [("done", "sort", None, "owner")])

    def test_the_one_who_stopped_it_does_not_lift_it(self):
        self.member("notes", run="always")
        self.cli("--by", "one", "stop", "notes", "x")
        rc, out, _ = self.cli("--by", "one", "start", "notes")
        self.assertEqual(rc, 1)
        self.assertIn("The owner lifts it", out)

    def test_a_program_stopped_on_purpose_is_not_started(self):
        cap.add(self.conn, "sorter", purpose="sorts", kind="program", by="t",
                start_how="run sorter.sh", location=["computer=laptop"])
        cap.add(self.conn, "cloud", purpose="a session on no computer", by="t",
                start_how="open it")
        for n in ("sorter", "cloud"):
            cap.confirm(self.conn, n)
            self.cli("stop", n, "broken")
            rc, out, _ = self.cli("start", n)
            self.assertEqual(rc, 1)
            self.assertIn(f"{n} was not started: stopped on purpose by", out)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reg_use").fetchone()[0], 0)
        self.assertEqual(self.wanted(T)["leave_down"], [])
        rc, out, _ = self.cli("start", "sorter", tty=True, answers=["yes"])
        self.assertEqual(rc, 0)
        self.assertIn("run sorter.sh", out)

    def test_a_second_stop_says_who_stopped_it(self):
        self.member("notes", run="always")
        self.cli("--by", "one", "stop", "notes", "moving")
        rc, out, _ = self.cli("--by", "two", "stop", "notes", "mine")
        self.assertIn("nothing changed: notes was already stopped on purpose by one", out)

    def test_a_mistyped_name_gets_a_hint(self):
        self.member("photos", run="on-demand")
        rc, out, _ = self.cli("start", "fotos")
        self.assertEqual(rc, 1)
        self.assertIn("no member is named 'fotos'", out)

    def test_wanted_json(self):
        self.member("notes", run="always")
        rc, out, _ = self.cli("wanted", "--json")
        res = json.loads(out)
        self.assertEqual((res["computer"], res["keeper"], [i["name"] for i in res["start"]]),
                         ("laptop", None, ["notes"]))

    def test_wanted_starting_not_now(self):
        self.member("notes", run="always")
        rc, out, _ = self.cli("wanted")
        self.assertEqual(rc, 0)
        self.assertIn("laptop: no keeper", out)
        self.assertIn("notes", out)
        rc, out, err = self.cli("starting", "notes")
        self.assertEqual(rc, 0, err)
        self.assertIn("Carry out its start line", out)
        self.assertIn("open a terminal in ~/work/notes", out)
        rc, _, err = self.cli("starting", "notes")
        self.assertEqual(rc, 2)
        self.assertIn("being started", err)
        rc, out, _ = self.cli("not-now", "notes", "too", "hot")
        self.assertIn("not now", out)
        rc, _, err = self.cli("not-now", "notes")
        self.assertEqual(rc, 2)

    def test_wanted_with_more_words_is_a_lookup(self):
        self.member("notes", run="always")
        rc, out, _ = self.cli("wanted", "posters")
        self.assertNotIn("no keeper", out)

    def test_set_keeper_waits_for_admission(self):
        self.member("ops")
        rc, out, _ = self.cli("set", "ops", "--keeper", "yes")
        self.assertEqual(rc, 0)
        self.assertIn("waits for the owner", out)
        self.assertEqual(cap.get(self.conn, "ops")["keeper"], 0)

    def test_show_has_the_runs(self):
        self.member("notes", run="always")
        self.cli("starting", "notes")
        rc, out, _ = self.cli("show", "notes")
        self.assertIn("starting by", out)
        self.assertIn("runs: always", out)

    def test_brief_line(self):
        self.member("notes", run="always")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch("fornixdb.capability.this_computer", return_value=self.comp):
            cli_main(["--db", str(self.path), "--no-shared", "brief"])
        self.assertIn("registry: 1 thing waits for the owner: `registry map`", out.getvalue())

    def test_no_brief_line_while_the_owners_list_is_empty(self):
        self.member("photos", run="on-demand")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch("fornixdb.capability.this_computer", return_value=self.comp):
            cli_main(["--db", str(self.path), "--no-shared", "brief"])
        self.assertNotIn("for the owner", out.getvalue())


class McpTest(RunCase):
    def mcp(self, hosted=False):
        from fornixdb.adapters.mcp_server import FornixMCP
        m = FornixMCP(db_path=self.path, shared=False)
        self.addCleanup(m.store.close)
        if hosted:
            m.origin = {"via": "connector", "client_id": "c", "client": "someone"}
        return m

    def test_local_actions(self):
        self.member("photos", run="on-demand")
        self.member("notes", run="always")
        m = self.mcp()
        with mock.patch("fornixdb.capability.this_computer", return_value=self.comp):
            said = m.update_provider("photos", "start", note="sort the batch")
            self.assertIn("you are listed as using photos", said)
            self.assertIn("laptop: no keeper", m.find_provider(wanted=True))
            self.assertIn("Carry out its start line", m.update_provider("photos", "starting"))
            self.assertIn("not now", m.update_provider("notes", "not_now", note="too hot"))
            self.assertIn("released photos", m.update_provider("photos", "release"))
            self.assertIn("stopped on purpose", m.update_provider("notes", "stop", note="x"))
            self.assertIn("was not started", m.update_provider("notes", "start"))
            self.assertIn("starting by", m.find_provider(name="photos"))

    def test_hosted_login_may_ask_for_a_start_but_not_stop(self):
        self.member("photos", run="on-demand")
        m = self.mcp(hosted=True)
        said = m.update_provider("photos", "start", note="need it")
        self.assertIn("asked for by a hosted login", said)
        self.assertIn("tell the owner", said)       # nobody keeps that computer
        self.assertNotIn("keeper sees", said)
        self.assertIn("(a hosted login)", m.find_provider(name="photos"))
        self.assertIn("released photos", m.update_provider("photos", "release"))
        self.assertIn("you were not listed", m.update_provider("photos", "release"))
        u = self.conn.execute("SELECT by, by_uid FROM reg_use").fetchone()
        self.assertIsNone(u["by_uid"])
        self.assertIn("registry:", m.update_provider("photos", "stop"))
        self.assertIn("own computer", m.update_provider("photos", "starting"))
        self.assertIn("which computer", m.find_provider(wanted=True))

    def test_release_with_an_outcome_local_and_hosted(self):
        self.member("photos", run="on-demand")
        for hosted in (False, True):
            m = self.mcp(hosted=hosted)
            with mock.patch("fornixdb.capability.this_computer", return_value=self.comp):
                m.update_provider("photos", "start", note="sort the batch")
                said = m.update_provider("photos", "release", outcome="failed", note="no disk")
            self.assertIn("released photos; recorded: failed.", said)
        got = [(r["outcome"], r["request"], r["note"])
               for r in cap.records(self.conn, "photos")]
        self.assertEqual(got, [("failed", "sort the batch", "no disk")] * 2)

    def test_a_start_reads_the_hosts_session_list_first(self):
        self.member("notes", run="always")
        live = [{"session_id": "s1", "facts": {"folder": str(self.work / "notes")},
                 "reach": "claude-code", "started": None}]
        m = self.mcp()
        with mock.patch("fornixdb.capability.this_computer", return_value=self.comp), \
                mock.patch("fornixdb.adapters.claude_code_sessions.live_sessions",
                           return_value=live):
            self.assertIn("notes is up", m.update_provider("notes", "starting"))
            self.assertNotIn("open a terminal", m.find_provider(wanted=True))


if __name__ == "__main__":
    unittest.main()
