"""Command forms that agents tried and that used to be refused."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from fornixdb.cli import main
from fornixdb.core import MemoryStore


class TestCommandForms(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "m.db")
        self.s = MemoryStore(db_path=self.db)

    def tearDown(self):
        self.s.close()
        self.tmp.cleanup()

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = main(["--db", self.db, "--no-shared", *map(str, argv)])
            except SystemExit as e:
                rc = e.code
        return rc, out.getvalue(), err.getvalue()

    def count(self):
        return self.s.conn.execute("SELECT count(*) FROM memory").fetchone()[0]

    def row(self, i):
        return self.s.conn.execute("SELECT * FROM memory WHERE id = ?", (i,)).fetchone()

    def test_timeline_without_a_time_lists_the_latest(self):
        for n in range(4):
            self.s.store(f"garden note {n}", project="garden",
                         event_time=f"2026-0{n + 1}-01T10:00:00")
        self.s.store("kitchen note", project="kitchen")
        rc, out, _ = self.run_cli("timeline", "--project", "garden", "--limit", 2)
        self.assertEqual(rc, 0)
        self.assertNotIn("garden note 1", out)
        self.assertLess(out.index("garden note 2"), out.index("garden note 3"))
        self.assertNotIn("kitchen", out)

    def test_brief_does_not_ask_a_new_store_to_consolidate(self):
        for n in range(5):
            self.assertNotIn("consolidation DUE", self.run_cli("brief")[1])
            self.s.store(f"garden note {n}")
        self.assertIn("consolidation DUE", self.run_cli("brief")[1])

    def test_the_gist_may_stand_alone(self):
        rc, _, _ = self.run_cli("store", "the pump runs at noon", "--topic", "pump")
        self.assertEqual((rc, self.row(1)["gist"]), (0, "the pump runs at noon"))
        for argv in ((), ("one", "--gist", "two"), ("--gist", "the", "pump")):
            self.assertEqual(self.run_cli("store", *argv)[0], 2, argv)
        self.assertEqual(self.count(), 1)

    def test_store_supersedes(self):
        a, b = self.s.store("the pump runs at noon"), self.s.store("a pump note", name="pump")
        rc, out, _ = self.run_cli("store", "--gist", "the pump runs at dawn",
                                  "--supersedes", a, "--supersedes", "pump")
        self.assertEqual(rc, 0)
        self.assertIn(f"supersedes #{a}", out)
        self.assertEqual([self.row(i)["superseded_by"] for i in (a, b)], [3, 3])

    def test_a_wrong_number_stores_nothing(self):
        a, b = self.s.store("the pump runs at noon"), self.s.store("the pump runs at dawn")
        self.s.supersede(a, b)
        for ref, why in ((a, f"replaced by #{b}"), (99, "no memory #99"),
                         ("well", "no memory is named 'well'"), ("shared:1", "shared tier")):
            rc, _, err = self.run_cli("store", "--gist", "x", "--supersedes", ref)
            self.assertEqual(rc, 1)
            self.assertIn("not stored", err)
            self.assertIn(why, err)
        self.assertEqual(self.count(), 2)

    def test_same_name_and_supersedes_name_one_memory(self):
        a = self.s.store("the pump runs at noon", name="pump")
        rc, _, _ = self.run_cli("store", "--gist", "the pump runs at dawn",
                                "--name", "pump", "--supersedes", a)
        self.assertEqual((rc, self.row(a)["superseded_by"]), (0, 2))

    def test_names_in_supersede_link_and_unlink(self):
        a, b = self.s.store("pump note", name="pump"), self.s.store("well note", name="well")
        self.assertEqual(self.run_cli("link", "well", "pump")[0], 0)
        self.assertEqual(self.run_cli("unlink", "well", a)[0], 0)
        rc, _, err = self.run_cli("link", "well", "roof")
        self.assertEqual(rc, 1)
        self.assertIn("no memory is named 'roof'", err)
        self.assertEqual(self.run_cli("supersede", "pump", "well")[0], 0)
        self.assertEqual(self.row(a)["superseded_by"], b)

    def test_a_number_nobody_has_and_a_link_to_itself(self):
        a = self.s.store("pump note", name="pump")
        for verb in ("link", "unlink", "supersede"):
            for ref in (77, "9" * 20, "9" * 5000):
                for pair in ((a, ref), (ref, a)):
                    rc, _, err = self.run_cli(verb, *pair)
                    self.assertEqual(rc, 1)
                    self.assertIn("no memory #", err)
        rc, _, err = self.run_cli("link", "pump", a)
        self.assertEqual(rc, 1)
        self.assertIn("cannot link to itself", err)
        self.assertEqual(self.s.conn.execute("SELECT count(*) FROM memory_link").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
