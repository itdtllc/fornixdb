"""A file that cannot be used as a store: a sentence, no traceback, and the
file is left as it was."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fornixdb import cli, db
from fornixdb.adapters import mcp_server
from fornixdb.core import MemoryStore


class TestUnusableStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        good = self.dir / "good.db"
        c = db.connect(good)
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        c.close()
        self.good = good.read_bytes()

    def tearDown(self):
        self.tmp.cleanup()

    def _says(self, path, *words):
        before = path.read_bytes() if path.is_file() else None
        for run in (lambda: cli.main(["--db", str(path), "--no-shared", "recall", "apples"]),
                    lambda: cli.main(["--db", str(path), "--no-shared", "store", "--gist", "x"]),
                    lambda: mcp_server.main(["--db", str(path), "--no-shared"])):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(run(), 1)
            for w in (str(path), *words):
                self.assertIn(w, err.getvalue())
        if before is not None:
            self.assertEqual(path.read_bytes(), before)

    def test_not_a_database(self):
        p = self.dir / "letter.db"
        p.write_bytes(b"this is a letter to my aunt\n" * 50)
        self._says(p, "not a FornixDB store")

    def test_damaged(self):
        p = self.dir / "cut.db"
        p.write_bytes(self.good[:len(self.good) // 2])
        self._says(p, "damaged", "backup")

    def test_a_folder(self):
        self._says(self.dir, "cannot be opened")

    def test_another_programs_database(self):
        p = self.dir / "recipes.db"
        c = sqlite3.connect(p)
        c.execute("CREATE TABLE recipe (name TEXT)")
        c.commit()
        c.close()
        self._says(p, "another program's database")

    @unittest.skipIf(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0,
                     "file modes do not stop this user")
    def test_read_only(self):
        p = self.dir / "ro.db"
        p.write_bytes(self.good)
        p.chmod(0o400)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = cli.main(["--db", str(p), "--no-shared", "store", "--gist", "x"])
        self.assertEqual(rc, 1)
        self.assertIn("read-only", err.getvalue())

    def test_empty_or_half_made_files_become_a_store(self):
        for name, sql in (("empty.db", None), ("half.db", "CREATE TABLE meta (key TEXT "
                                               "PRIMARY KEY, value TEXT)")):
            p = self.dir / name
            c = sqlite3.connect(p)
            if sql:
                c.execute(sql)
                c.commit()
            c.close()
            p.touch()
            c = db.connect(p)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM memory").fetchone()[0], 0)
            c.close()

    def _pair(self):
        """An own store and a shared one, each with rows of its own."""
        own, shared = self.dir / "own.db", self.dir / "shared.db"
        for p in (own, shared):
            st = MemoryStore(db_path=p)
            with db.without_disk_wait(st.conn):
                for i in range(40):
                    st.store(gist=f"apples, crate {i}", detail="x" * 3000)
            st.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            st.close()
        return own, shared

    def _run(self, own, shared, *args):
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"FORNIXDB_SHARED_DB": str(shared)}), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = cli.main(["--db", str(own), *args])
        return rc, err.getvalue()

    def test_damage_in_the_shared_store_is_not_put_on_the_own_one(self):
        own, shared = self._pair()
        c = sqlite3.connect(shared)
        size = c.execute("PRAGMA page_size").fetchone()[0]
        root = c.execute("SELECT rootpage FROM sqlite_master WHERE name = 'memory'").fetchone()[0]
        c.close()
        for whole in (False, True):         # its rows, then also its first page
            b = bytearray(shared.read_bytes())
            start = (root - 1) * size
            b[start if whole else start + size // 2:start + size] = \
                b"\x55" * (size if whole else size - size // 2)
            shared.write_bytes(bytes(b))
            for args in (["recall", "apples"], ["brief"]):
                rc, said = self._run(own, shared, *args)
                self.assertEqual(rc, 1, said)
                self.assertIn(f"the store at {shared} is damaged", said)
                self.assertNotIn(str(own), said)

    def test_an_error_met_while_reading_rows_is_looked_up(self):
        own, shared = self._pair()
        e = sqlite3.DatabaseError("database disk image is malformed")
        self.assertIn("finds no damage", db.store_trouble(e, own, shared))
        self.assertNotIn("backup", db.store_trouble(e, own, shared))
        shared.write_bytes(shared.read_bytes()[:20000])
        said = db.store_trouble(e, own, shared)
        self.assertIn(f"the store at {shared} is damaged", said)
        self.assertNotIn(str(own), said)

    def test_a_busy_shared_store_is_named(self):
        own, shared = self._pair()
        busy = sqlite3.connect(shared, isolation_level=None)
        busy.execute("BEGIN IMMEDIATE")
        try:
            with mock.patch.object(db, "DEFAULT_BUSY_TIMEOUT_MS", 50):
                rc, said = self._run(own, shared, "store", "--shared", "--gist", "x")
        finally:
            busy.execute("ROLLBACK")
            busy.close()
        self.assertEqual(rc, 1, said)
        self.assertIn(f"the store at {shared} is busy", said)
        self.assertNotIn(str(own), said)

    def test_our_own_mistake_keeps_its_traceback(self):
        self.assertIsNone(db.store_trouble(sqlite3.OperationalError("no such column: x"), "p"))
        self.assertIsNone(db.store_trouble(ValueError("locked"), "p"))


if __name__ == "__main__":
    unittest.main()
