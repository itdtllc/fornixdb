"""Wrong values on the command line: a sentence and exit 1 or 2, no traceback."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fornixdb import cli


class TestWrongValues(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self._run("store", "--gist", "apples in the cellar")

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            try:
                rc = cli.main(["--db", str(self.dir / "t.db"), "--no-shared", *argv])
            except SystemExit as e:
                rc = e.code
        return rc, err.getvalue()

    def test_a_sentence(self):
        gone, big = str(self.dir / "gone.md"), "9" * 20
        for argv, word in (
                (["import-markdown", gone], gone), (["merge", gone], gone),
                (["eval", gone], gone), (["export-markdown", str(self.dir), "--document", str(self.dir)],
                                         str(self.dir)),
                (["recall", "apples", "--limit", big], "too large"),
                (["brief", "--days", big], "too large"),
                (["due", "--upcoming", "nan"], "--upcoming"),
                (["due", "--upcoming", "soon"], "invalid number value"),
                (["store", "--gist", "x", "--salience", "inf"], "--salience"),
                (["store", "--gist", "broken \udcff"], "broken character"),
                (["tag", "99", "fruit"], "no memory #99")):
            with self.subTest(argv=argv):
                rc, said = self._run(*argv)
                self.assertIn(rc, (1, 2))
                self.assertIn(word, said)
                self.assertNotIn("Traceback", said)

    def test_our_own_mistake_keeps_its_traceback(self):
        inside = UnicodeEncodeError("utf-8", "\udcff", 0, 1, "surrogates not allowed")
        for e in (KeyError("x"), ValueError("x"), OSError("no file named"), inside,
                  OverflowError("cannot convert float infinity to integer")):
            with mock.patch.object(cli, "_main", side_effect=e), self.assertRaises(type(e)):
                self._run("stats")

    def test_a_path_is_not_a_number(self):
        e = OverflowError("cannot convert float infinity to integer")
        for name in ("tmp3e7k", "run_20261226203200"):
            self.dir = Path(self.tmp.name) / name
            self.dir.mkdir()
            with self.subTest(name), mock.patch.object(cli, "_main", side_effect=e), \
                    self.assertRaises(OverflowError):
                self._run("stats")
        for word in ("9" * 20, "1e400", "-1e+400", "--limit=1e400", "in 99999999999 days"):
            with self.subTest(word), mock.patch.object(cli, "_main", side_effect=e):
                self.assertIn("too large", self._run("recall", word)[1])

    def test_both_files_are_named(self):
        e = OSError(18, "Cross-device link", "one.db", None, "two.db")
        with mock.patch.object(cli, "_main", side_effect=e):
            self.assertIn("one.db -> two.db: Cross-device link", self._run("stats")[1])


if __name__ == "__main__":
    unittest.main()
