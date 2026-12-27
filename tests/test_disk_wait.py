"""Only what may be lost skips the wait for the disk; every connection is back
to the full setting afterwards."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fornixdb.auth import AuthStore
from fornixdb.db import connect, without_disk_wait

FULL, NORMAL = 2, 1


def setting(conn) -> int:
    return conn.execute("PRAGMA synchronous").fetchone()[0]


class DiskWaitTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.d = Path(d.name)

    def store(self):
        c = connect(self.d / "f.db")
        self.addCleanup(c.close)
        return c

    def test_a_new_and_an_existing_store_end_with_the_full_setting(self):
        self.assertEqual(setting(self.store()), FULL)
        self.assertEqual(setting(self.store()), FULL)

    def test_the_last_seen_note_only(self):
        a = AuthStore(self.d / "auth.db")
        self.addCleanup(a.close)
        self.assertEqual(setting(a.conn), FULL)
        cid, tok = a.create_static("laptop")
        seen = []
        a.conn.set_trace_callback(seen.append)
        a.authenticate(tok, "10.0.0.1")
        a.conn.set_trace_callback(None)
        at = [next(i for i, s in enumerate(seen) if w in s) for w in
              ("synchronous = NORMAL", "UPDATE client", "COMMIT", "synchronous = FULL")]
        self.assertEqual(at, sorted(at), seen)
        self.assertEqual(setting(a.conn), FULL)
        other = AuthStore(self.d / "auth.db")           # another process sees the note
        self.addCleanup(other.close)
        self.assertEqual(tuple(other.conn.execute(
            "SELECT calls, last_ip FROM client WHERE client_id = ?", (cid,)).fetchone()),
            (1, "10.0.0.1"))

    def test_a_failure_puts_the_setting_back(self):
        c = self.store()
        with self.assertRaises(ZeroDivisionError):
            with without_disk_wait(c):
                self.assertEqual(setting(c), NORMAL)
                c.execute("INSERT INTO meta(key, value) VALUES ('x', '1')")
                1 / 0
        self.assertEqual(setting(c), FULL)
        self.assertIsNone(c.execute("SELECT 1 FROM meta WHERE key = 'x'").fetchone())

    def test_a_transaction_left_open_is_told_and_the_setting_put_back(self):
        c = self.store()
        with self.assertRaises(sqlite3.ProgrammingError):
            with without_disk_wait(c):
                c.execute("INSERT INTO meta(key, value) VALUES ('x', '1')")
        self.assertFalse(c.in_transaction)
        self.assertEqual(setting(c), FULL)

    def test_without_wal_it_waits_as_always(self):
        c = self.store()
        self.assertEqual(c.execute("PRAGMA journal_mode = DELETE").fetchone()[0], "delete")
        with without_disk_wait(c):
            self.assertEqual(setting(c), FULL)

    def test_inside_a_transaction_nothing_changes(self):
        c = self.store()
        c.execute("BEGIN IMMEDIATE")
        with without_disk_wait(c):
            self.assertEqual(setting(c), FULL)
        self.assertTrue(c.in_transaction)
        c.rollback()


if __name__ == "__main__":
    unittest.main()
