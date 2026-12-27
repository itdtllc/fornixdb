"""`brief` names the project's GOALS.md, found from the working directory."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from fornixdb.cli import main
from fornixdb.context import goals_file
from fornixdb.core import MemoryStore


class TestGoalsFile(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name).resolve()
        self.repo = self.top / "garden"
        self.sub = self.repo / "src" / "beds"
        self.sub.mkdir(parents=True)
        (self.repo / ".git").mkdir()
        self.db = str(self.top / "m.db")
        MemoryStore(self.db).close()
        self.addCleanup(os.chdir, os.getcwd())

    def brief(self, *more, first=()):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["--db", self.db, *first, "brief", *more])
        return out.getvalue()

    def test_found_from_a_folder_below(self):
        goals = self.repo / "GOALS.md"
        goals.write_text("grow SECRETWORD", encoding="utf-8")
        self.assertEqual(goals_file(str(self.sub)), str(goals))
        os.chdir(self.sub)
        text = self.brief()
        self.assertIn(str(goals), text)
        self.assertNotIn("SECRETWORD", text)
        self.assertEqual(json.loads(self.brief(first=["--json"]))["goals_file"], str(goals))
        self.assertNotIn("goals:", self.brief("--project", "other"))

    def test_a_file_above_the_repository_is_not_this_projects(self):
        (self.top / "GOALS.md").write_text("not ours", encoding="utf-8")
        self.assertIsNone(goals_file(str(self.sub)))
        os.chdir(self.sub)
        self.assertNotIn("goals:", self.brief())


if __name__ == "__main__":
    unittest.main()
