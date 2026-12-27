"""`fornixdb backup`: consistent online copies while writers run, owner-only
files, rotation, and a restore that reads back the same memory."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import io
import os
import stat
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import backup as bk
from fornixdb import cli
from fornixdb.auth import AuthStore
from fornixdb.core import MemoryStore
from fornixdb.db import StoreUnusable, refuse_emptied


class TestBackup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.db = self.d / "fornix.db"
        s = MemoryStore(db_path=str(self.db))
        for i in range(30):
            s.store(f"fact {i} about gears", "detail " * 50, project="Gears")
        s.close()
        self.out = self.d / "backups"

    def tearDown(self):
        self.tmp.cleanup()

    def test_copy_is_complete_and_restorable(self):
        res = bk.backup([self.db], self.out)
        (copy,) = res["written"]
        info = bk.verify(copy)
        self.assertEqual(info["integrity"], "ok")
        self.assertEqual(info["memories"], 30)
        restored = self.d / "restored.db"
        restored.write_bytes(copy.read_bytes())
        s = MemoryStore(db_path=str(restored))
        try:
            hits = s.recall("gears")
            self.assertTrue(hits)
        finally:
            s.close()

    @unittest.skipIf(os.name == "nt", "POSIX mode bits")
    def test_owner_only(self):
        (copy,) = bk.backup([self.db], self.out)["written"]
        self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o700)

    def test_consistent_while_writing(self):
        stop = threading.Event()

        def writer():
            s = MemoryStore(db_path=str(self.db))
            try:
                i = 0
                while not stop.is_set():
                    s.store(f"busy write {i}", "x" * 200)
                    i += 1
            finally:
                s.close()

        t = threading.Thread(target=writer)
        t.start()
        try:
            copies = [bk.backup([self.db], self.out, keep=0,
                                now=datetime(2026, 1, 1) + timedelta(seconds=n))
                      ["written"][0] for n in range(3)]
        finally:
            stop.set()
            t.join()
        for c in copies:
            info = bk.verify(c)
            self.assertEqual(info["integrity"], "ok")
            self.assertGreaterEqual(info["memories"], 30)

    def test_rotation_keeps_newest(self):
        for n in range(5):
            bk.backup([self.db], self.out, keep=2,
                      now=datetime(2026, 1, 1) + timedelta(minutes=n))
        names = sorted(p.name for p in self.out.iterdir())
        self.assertEqual(names, ["fornix-20260101-000300.db", "fornix-20260101-000400.db"])

    def test_missing_source_skipped(self):
        res = bk.backup([self.db, self.d / "nope.db"], self.out)
        self.assertEqual(len(res["written"]), 1)
        self.assertEqual(res["skipped"], [self.d / "nope.db"])

    def test_cli_includes_auth_db(self):
        a = AuthStore(self.d / "auth.db")
        a.init_owner("correct horse battery staple 42", "http://127.0.0.1:8765")
        a.close()
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["--db", str(self.db), "--no-shared", "backup",
                           "--to", str(self.out)])
        self.assertEqual(rc, 0)
        stems = sorted(p.name.rsplit("-", 2)[0] for p in self.out.iterdir())
        self.assertEqual(stems, ["auth", "fornix"])
        self.assertIn("30 memories", buf.getvalue())

    def test_cli_verify(self):
        (copy,) = bk.backup([self.db], self.out)["written"]
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["backup", "--verify", str(copy)])
        self.assertEqual(rc, 0)
        self.assertIn("integrity  ok", buf.getvalue())


class TestPutBack(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.db = self.d / "fornix.db"
        self._store("old", 10)
        (self.copy,) = bk.backup([self.db], self.d / "backups")["written"]

    def tearDown(self):
        self.tmp.cleanup()

    def _store(self, word, n):
        s = MemoryStore(db_path=str(self.db))
        for i in range(n):
            s.store(f"{word} fact {i}", "detail " * 300)
        s.close()

    def _gists(self):
        s = MemoryStore(db_path=str(self.db))
        try:
            self.assertEqual(s.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            return {r[0].split()[0] for r in s.conn.execute("SELECT gist FROM memory")}, \
                s.conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0]
        finally:
            s.close()

    def _cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(["--db", str(self.db), *argv])
        return rc, out.getvalue() + err.getvalue()

    def test_over_a_damaged_store_with_its_wal(self):
        """As after a crash: the -wal of the damaged store is still there."""
        s = MemoryStore(db_path=str(self.db))
        for i in range(20):
            s.store(f"new fact {i}", "detail " * 300)
        wal = Path(str(self.db) + "-wal").read_bytes()
        s.close()
        self.assertTrue(wal)
        bad = self.db.read_bytes()[:5000]
        self.db.write_bytes(bad)
        Path(str(self.db) + "-wal").write_bytes(wal)
        rc, said = self._cli("backup", "--put-back", str(self.copy))
        self.assertEqual(rc, 0, said)
        self.assertIn("10 memories", said)
        self.assertFalse(Path(str(self.db) + "-wal").exists())
        self.assertEqual(self._gists(), ({"old"}, 10))
        aside = [p for p in sorted(self.d.glob("fornix.db.aside-*"))
                 if not p.name.endswith("-shm")]    # (reading the store may make one)
        self.assertEqual([p.read_bytes() for p in aside], [bad, wal], said)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.db.stat().st_mode), 0o600)
        self.assertTrue(self.copy.exists())

    def test_an_emptied_store_keeps_its_wal(self):
        """SQLite deletes the -wal of a 0-byte file at any opening, read-only too."""
        s = MemoryStore(db_path=str(self.db))
        s.store("newest fact", "detail " * 300)
        wal = Path(str(self.db) + "-wal")
        kept = wal.read_bytes()
        s.close()
        self.db.write_bytes(b"")
        wal.write_bytes(kept)
        for argv in (["stats"], ["store", "--gist", "x"], ["doctor"],
                     ["backup", "--to", str(self.d / "b2")], ["backup", "--verify", str(self.db)]):
            with self.subTest(argv=argv[0]):
                rc, said = self._cli(*argv)
                self.assertEqual(rc, 1, said)
                self.assertIn("can still hold memories", said)
                self.assertEqual((self.db.stat().st_size, wal.read_bytes()), (0, kept))
        # beside a healthy store: as the shared one, as a merge's source, in `usage`
        own = str(self.d / "own.db")
        for argv in (["--db", own, "stats"], ["--db", own, "registry", "list"],
                     ["--db", own, "usage"], ["--db", own, "--no-shared", "merge", str(self.db)]):
            with mock.patch.dict(os.environ, {"FORNIXDB_SHARED_DB": str(self.db)}), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                cli.main(argv)
            self.assertEqual((self.db.stat().st_size, wal.read_bytes()), (0, kept), argv)
        rc, said = self._cli("backup", "--put-back", str(self.copy))
        self.assertEqual(rc, 0, said)
        self.assertEqual(self._gists(), ({"old"}, 10))
        (aside,) = self.d.glob("fornix.db.aside-*-wal")
        self.assertEqual(aside.read_bytes(), kept)

    def test_an_emptied_store_behind_a_link(self):
        """The -wal is beside the real file, not beside the link."""
        s = MemoryStore(db_path=str(self.db))
        s.store("newest fact", "detail " * 300)
        wal = Path(str(self.db) + "-wal")
        kept = wal.read_bytes()
        s.close()
        self.db.write_bytes(b"")
        wal.write_bytes(kept)
        (self.d / "links").mkdir()
        link = self.d / "links" / "mine.db"
        try:
            link.symlink_to(self.db)
        except OSError as e:                    # Windows without the right to make links
            self.skipTest(f"no links here: {e}")
        real, self.db = self.db, link
        rc, said = self._cli("stats")
        self.assertEqual(rc, 1, said)
        self.assertIn("can still hold memories", said)
        self.assertEqual((real.stat().st_size, wal.read_bytes()), (0, kept))
        rc, said = self._cli("backup", "--put-back", str(self.copy))
        self.assertEqual(rc, 0, said)
        self.assertTrue(link.is_symlink())
        self.assertEqual(self._gists(), ({"old"}, 10))
        self.db = real
        self.assertEqual(self._gists(), ({"old"}, 10))
        (aside,) = self.d.glob("fornix.db.aside-*-wal")
        self.assertEqual(aside.read_bytes(), kept)

    def test_a_wal_beside_the_link(self):
        """Where SQLite keeps it on Windows."""
        (self.d / "links").mkdir()
        link = self.d / "links" / "mine.db"
        try:
            link.symlink_to(self.db)
        except OSError as e:
            self.skipTest(f"no links here: {e}")
        self.db.write_bytes(b"")
        wal = Path(str(link) + "-wal")
        wal.write_bytes(b"newest")
        with self.assertRaises(StoreUnusable):
            refuse_emptied(link)
        bk.put_back(self.copy, link)
        self.assertFalse(wal.exists())
        (aside,) = link.parent.glob("mine.db.aside-*-wal")
        self.assertEqual(aside.read_bytes(), b"newest")
        self.assertTrue(link.is_symlink())
        self.assertEqual(self._gists(), ({"old"}, 10))

    def test_an_emptied_auth_db_keeps_its_wal(self):
        path = self.d / "srv" / "auth.db"
        a = AuthStore(path)
        wal = Path(str(path) + "-wal")
        kept = wal.read_bytes()
        self.assertTrue(kept)
        a.close()
        path.write_bytes(b"")
        wal.write_bytes(kept)
        with self.assertRaises(StoreUnusable) as e:
            AuthStore(path)
        self.assertIn("server init", str(e.exception))
        self.assertNotIn("--put-back", str(e.exception))
        self.assertEqual((path.stat().st_size, wal.read_bytes()), (0, kept))

    def test_a_copy_that_fails_leaves_nothing_behind(self):
        def full(src, dest):
            dest.with_name(dest.name + ".part").write_bytes(b"half")
            raise OSError(28, "No space left on device")
        with mock.patch.object(bk, "_copy", full):
            rc, said = self._cli("backup", "--put-back", str(self.copy))
        self.assertEqual(rc, 1)
        self.assertIn("nothing was changed", said)
        self.assertIn("No space left", said)
        self.assertEqual(list(self.d.glob("*.new*")) + list(self.d.glob("*.aside-*")), [])
        self.assertEqual(self._gists(), ({"old"}, 10))

    def test_detail_the_backup_lacks_is_told(self):
        with mock.patch.object(bk, "put_back", return_value={
                "aside": [], "memories": 3, "missing": 2}):
            self.assertIn("detail of 2 old memories", self._cli(
                "backup", "--put-back", str(self.copy))[1])

    def test_where_no_store_is_left(self):
        self.db.unlink()
        rc, said = self._cli("backup", "--put-back", str(self.copy))
        self.assertEqual(rc, 0, said)
        self.assertEqual(self._gists(), ({"old"}, 10))

    def test_refused_while_a_session_has_it_open(self):
        s = MemoryStore(db_path=str(self.db))       # idle, as an AI app between two calls
        s.brief()
        try:
            rc, said = self._cli("backup", "--put-back", str(self.copy))
            self.assertEqual(rc, 1)
            self.assertIn("open in another program", said)
            s.store("still works", "after the refusal")
        finally:
            s.close()
        self.assertEqual(self._gists()[1], 11)
        self.assertEqual(list(self.d.glob("*.aside-*")) + list(self.d.glob("*.new*")), [])

    def test_only_a_good_backup_is_put_back(self):
        cut = self.d / "cut.db"
        cut.write_bytes(self.copy.read_bytes()[:20000])
        letter = self.d / "letter.db"
        letter.write_text("dear aunt " * 100)
        other = self.d / "other.db"
        AuthStore(other).close()
        before = self.db.read_bytes()
        for f in (cut, letter, other, self.db, self.d / "gone.db"):
            with self.subTest(file=f.name):
                rc, said = self._cli("backup", "--put-back", str(f))
                self.assertEqual(rc, 1)
                self.assertIn("nothing was changed", said)
                self.assertEqual(self.db.read_bytes(), before)

    def test_a_step_that_fails_is_taken_back(self):
        real = os.replace

        def replace(a, b):
            if ".new-" in str(a) and not str(a).endswith(".part"):
                raise PermissionError(13, "in use", str(b))
            return real(a, b)
        with mock.patch.object(bk.os, "replace", replace), self.assertRaises(bk.PutBackRefused):
            bk.put_back(self.copy, self.db)
        self.assertEqual(self._gists(), ({"old"}, 10))
        self.assertEqual(list(self.d.glob("*.aside-*")) + list(self.d.glob("*.new*")), [])


if __name__ == "__main__":
    unittest.main()
