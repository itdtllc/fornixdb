"""`recall_memory` can keep to one project, and a wrong name never hides an answer."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from fornixdb.adapters.mcp_server import FornixMCP
from fornixdb.cli import main
from fornixdb.core import MemoryStore


class TestRecallProject(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "m.db")
        with MemoryStore(db_path=self.db) as s:
            s.store("the pump valve leaks when it is cold", project="garden")
            for n in range(6):
                s.store(f"pump valve note {n}: the pump valve was serviced", project="factory")
        self.mcp = FornixMCP(self.db, shared=False)

    def tearDown(self):
        for _, s in self.mcp.stores:
            s.close()
        self.tmp.cleanup()

    def test_only_that_project(self):
        out = self.mcp.recall_memory("pump valve", project="Garden")
        self.assertIn("leaks when it is cold", out)
        self.assertNotIn("serviced", out)

    def test_a_wrong_name_falls_back_and_says_so(self):
        out = self.mcp.recall_memory("pump valve", project="gardn")
        self.assertIn("nothing about this in project 'gardn'", out)
        self.assertIn("pump valve", out.split("\n", 1)[1])

    def test_nothing_anywhere(self):
        out = self.mcp.recall_memory("zebra", project="garden")
        self.assertIn("Nothing relevant is stored", out)

    def test_blank_is_no_project(self):
        self.assertIn("serviced", self.mcp.recall_memory("pump valve", project=" "))

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(["--db", self.db, "--no-shared", *argv])
        return rc, out.getvalue(), err.getvalue()

    def test_the_command_line_names_the_closest_project(self):
        for argv in (("recall", "valve"), ("timeline", "today"), ("timeline",), ("brief",)):
            rc, _, err = self.cli(*argv, "--project", "gardn")
            self.assertEqual(rc, 0)
            self.assertIn("no memory here belongs to a project 'gardn'; similar: garden", err)
        rc, out, err = self.cli("--json", "recall", "valve", "--project", "gardn")
        self.assertEqual((rc, json.loads(out)), (0, []))

    def test_no_hint_when_the_project_is_known(self):
        for argv in (("recall", "zebra", "--project", "GARDEN"), ("recall", "zebra"),
                     ("timeline", "1999-01-01", "--project", "garden")):
            self.assertNotIn("belongs to a project", self.cli(*argv)[2])


if __name__ == "__main__":
    unittest.main()
