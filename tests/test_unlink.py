"""`unlink`: a link made by mistake can be taken back, and nothing else goes."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import cli
from fornixdb.core import MemoryStore


class TestUnlink(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "s.db")
        self.s = MemoryStore(db_path=self.db)
        self.a, self.b = self.s.store("the shed plan"), self.s.store("the roof quote")

    def tearDown(self):
        self.s.close()
        self.tmp.cleanup()

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["--db", self.db, "--no-shared", *map(str, argv)])
        return rc, out.getvalue() + err.getvalue()

    def links(self):
        return [tuple(r) for r in self.s.conn.execute("SELECT * FROM memory_link ORDER BY 1, 2, 3")]

    def test_the_command(self):
        self.s.link(self.a, self.b, "refines")
        rc, out = self.run_cli("unlink", self.a, self.b)
        self.assertEqual((rc, out.strip()), (0, f"#{self.a} no longer refines #{self.b}"))
        self.assertEqual(self.links(), [])
        self.assertEqual(self.s.conn.execute("SELECT count(*) FROM memory WHERE "
                                             "superseded_time IS NULL").fetchone()[0], 2)
        rc, out = self.run_cli("unlink", self.a, self.b)
        self.assertEqual(rc, 1)
        self.assertIn("has no link", out)

    def test_several_links_need_a_name(self):
        self.s.link(self.a, self.b, "refines")
        self.s.link(self.a, self.b, "relates")
        self.assertIn("say which", self.run_cli("unlink", self.a, self.b)[1])
        self.assertEqual(len(self.links()), 2)
        self.assertIn("it has: refines, relates", self.run_cli(
            "unlink", self.a, self.b, "--relation", "distinct")[1])
        self.assertEqual(self.run_cli("unlink", self.a, self.b, "--relation", "refines")[0], 0)
        self.assertEqual(self.links(), [(self.a, self.b, "relates")])

    def test_the_other_way_round_is_pointed_out(self):
        self.s.link(self.a, self.b)
        rc, out = self.run_cli("unlink", self.b, self.a)
        self.assertEqual(rc, 1)
        self.assertIn(f"`unlink {self.a} {self.b}`", out)
        self.assertEqual(len(self.links()), 1)

    def test_a_real_replacement_keeps_its_record(self):
        self.s.supersede(self.a, self.b)
        rc, out = self.run_cli("unlink", self.b, self.a)
        self.assertEqual(rc, 1)
        self.assertIn(f"`restore {self.a}`", out)
        self.assertEqual(len(self.links()), 1)

    def test_hints_that_would_be_refused_are_not_given(self):
        self.s.supersede(self.a, self.b)
        out = self.run_cli("unlink", self.a, self.b)[1]
        self.assertNotIn("try", out)
        self.assertIn(f"#{self.b} replaced #{self.a}", out)
        copy = self.s.restore(self.a)["id"]
        out = self.run_cli("unlink", self.b, self.a)[1]
        self.assertNotIn("`restore", out)
        self.assertIn(f"#{copy} is a live copy", out)
        lone = self.s.store("forgotten and back")
        self.s.tombstone(lone)
        back = self.s.restore(lone)["id"]
        self.assertNotIn("`restore", self.run_cli("unlink", back, lone)[1])

    def test_a_replacement_that_never_happened_can_go(self):
        self.s.link(self.b, self.a, "supersedes")
        self.assertEqual(self.run_cli("unlink", self.b, self.a)[0], 0)
        self.assertEqual(self.links(), [])


if __name__ == "__main__":
    unittest.main()
