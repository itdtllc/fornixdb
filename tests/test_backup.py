"""`fornixdb backup`: consistent online copies while writers run, owner-only
files, rotation, and a restore that reads back the same memory."""

import io
import os
import stat
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import backup as bk
from fornixdb import cli
from fornixdb.auth import AuthStore
from fornixdb.core import MemoryStore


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


if __name__ == "__main__":
    unittest.main()
