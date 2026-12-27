"""`fornixdb push`: a machine's store moves into the hosted server over real
HTTP — chunked, resumable, owner-admin only, and safe to run again."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import push as pushmod
from fornixdb.core import FrozenStoreError, MemoryStore
from fornixdb.push import PushError, check_transport, mark_pushed, push, snapshot

from test_mcp_http import ServerCase, call

ADMIN = "memory.read memory.write owner-admin"


def _no_sleep(_s):
    pass


class PushCase(ServerCase):
    def setUp(self):
        super().setUp()
        self.ldir = tempfile.TemporaryDirectory()
        self.local_path = str(Path(self.ldir.name) / "laptop.db")
        self.local = MemoryStore(db_path=self.local_path)
        for i in range(25):
            self.local.store(f"laptop fact {i} about widgets",
                             f"detail {i} " + "x" * 400, project="Widgets")
        _, self.tok = self.auth.create_static("laptop", ADMIN)
        self._chunk = pushmod.CHUNK
        pushmod.CHUNK = 16 * 1024          # force many chunks on a small store

    def tearDown(self):
        pushmod.CHUNK = self._chunk
        self.local.close()
        self.ldir.cleanup()
        super().tearDown()

    def push(self, **kw):
        kw.setdefault("work_dir", Path(self.ldir.name))
        kw.setdefault("sleep", _no_sleep)
        return push(self.local.conn, self.base, kw.pop("token", self.tok), **kw)

    def server_rows(self):
        c = sqlite3.connect(self.db)
        try:
            return c.execute("SELECT gist, writer, project FROM memory "
                             "ORDER BY id").fetchall()
        finally:
            c.close()

    def admin_post(self, path, body, ctype="application/json", token=None):
        data = json.dumps(body).encode() if ctype == "application/json" else body
        import urllib.request
        req = urllib.request.Request(
            self.base + path, data=data, method="POST",
            headers={"Authorization": f"Bearer {token or self.tok}",
                     "Content-Type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")


class TestPush(PushCase):
    def test_push_moves_every_row_with_provenance(self):
        out = self.push()
        self.assertEqual(out["counts"]["inserted"], 25)
        rows = self.server_rows()
        self.assertEqual(len(rows), 25)
        self.assertTrue(all(w == "laptop" for _, w, _ in rows))   # token's name
        self.assertTrue(all(p == "Widgets" for _, _, p in rows))
        self.assertNotIn(self.ldir.name, json.dumps(out))         # no paths leak back

    def test_label_overrides_client_name(self):
        self.push(label="mac-dw")
        self.assertTrue(all(w == "mac-dw" for _, w, _ in self.server_rows()))

    def test_push_again_adds_nothing(self):
        self.push()
        self.local.store("one more after the first push", "new")
        out = self.push()
        self.assertEqual(out["counts"]["inserted"], 1)
        self.assertEqual(out["counts"]["already"], 25)
        self.assertEqual(len(self.server_rows()), 26)

    def test_dry_run_writes_nothing_on_the_server(self):
        out = self.push(dry_run=True)
        self.assertEqual(out["counts"]["inserted"], 25)
        self.assertEqual(self.server_rows(), [])
        self.assertEqual(self.push()["counts"]["inserted"], 25)   # then for real

    def test_needs_owner_admin(self):
        _, weak = self.auth.create_static("reader", "memory.read memory.write")
        with self.assertRaisesRegex(PushError, "owner-admin"):
            self.push(token=weak)
        self.assertEqual(self.server_rows(), [])

    def test_bad_token_refused(self):
        with self.assertRaisesRegex(PushError, "token refused"):
            self.push(token="fdb_nope")

    def test_revoked_client_refused(self):
        cid = self.auth.find_client("laptop")["client_id"]
        self.auth.revoke_client(cid)
        with self.assertRaises(PushError):
            self.push()

    def test_snapshot_gives_the_local_store_an_identity_and_is_owner_only(self):
        snap = snapshot(self.local.conn, Path(self.ldir.name))
        try:
            if os.name != "nt":   # no mode bits on Windows (icacls sets the ACL)
                self.assertEqual(oct(snap.stat().st_mode & 0o777), "0o600")
            uid = self.local.conn.execute(
                "SELECT value FROM meta WHERE key='store_uuid'").fetchone()[0]
            c = sqlite3.connect(snap)
            self.assertEqual(c.execute("SELECT value FROM meta WHERE key='store_uuid'")
                             .fetchone()[0], uid)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM memory").fetchone()[0], 25)
            c.close()
        finally:
            snap.unlink()

    def test_snapshot_is_removed_after_push(self):
        self.push()
        self.assertEqual(list(Path(self.ldir.name).glob("fornixdb-push-*")), [])

    def test_mark_pushed_and_freeze(self):
        self.push()
        mark_pushed(self.local.conn, self.base + "/mcp", freeze=True)
        meta = dict(self.local.conn.execute("SELECT key, value FROM meta").fetchall())
        self.assertEqual(meta["pushed_to"], self.base)
        self.assertEqual(meta["frozen"], "on")
        fresh = MemoryStore(db_path=self.local_path)
        try:
            with self.assertRaises(FrozenStoreError):
                fresh.store("after the freeze", "refused")
        finally:
            fresh.close()


class TestUploadProtocol(PushCase):
    """The three endpoints, driven by hand."""

    def start(self, data: bytes):
        import hashlib
        return self.admin_post("/admin/import/start",
                               {"size": len(data),
                                "sha256": hashlib.sha256(data).hexdigest()})

    def test_resume_same_bytes_returns_progress(self):
        data = b"SQLite format 3\x00" + b"z" * 5000
        st, r = self.start(data)
        self.assertEqual((st, r["received"]), (200, 0))
        st, r2 = self.admin_post(f"/admin/import/chunk?id={r['id']}&offset=0",
                                 data[:2000], "application/octet-stream")
        self.assertEqual(r2["received"], 2000)
        st, again = self.start(data)
        self.assertEqual((again["id"], again["received"]), (r["id"], 2000))

    def test_repeated_chunk_accepted_gap_refused(self):
        data = b"a" * 3000
        _, r = self.start(data)
        uid = r["id"]
        self.admin_post(f"/admin/import/chunk?id={uid}&offset=0", data[:1000],
                        "application/octet-stream")
        st, d = self.admin_post(f"/admin/import/chunk?id={uid}&offset=0", data[:1000],
                                "application/octet-stream")
        self.assertEqual((st, d["received"]), (200, 1000))      # retry, no double write
        st, d = self.admin_post(f"/admin/import/chunk?id={uid}&offset=2000",
                                data[2000:], "application/octet-stream")
        self.assertEqual((st, d["received"]), (409, 1000))
        st, d = self.admin_post(f"/admin/import/chunk?id={uid}&offset=1000",
                                b"b" * 5000, "application/octet-stream")
        self.assertEqual(st, 400)                                # more than announced

    def test_checksum_mismatch_discards(self):
        import hashlib
        data = b"q" * 100
        st, r = self.admin_post("/admin/import/start",
                                {"size": 100, "sha256": hashlib.sha256(b"other").hexdigest()})
        self.admin_post(f"/admin/import/chunk?id={r['id']}&offset=0", data,
                        "application/octet-stream")
        st, d = self.admin_post("/admin/import/commit", {"id": r["id"]})
        self.assertEqual(st, 400)
        self.assertIn("checksum", d["error"])
        self.assertEqual(list(self.hub.import_dir.glob("*")), [])

    def test_not_a_store_refused(self):
        data = b"definitely not sqlite" * 10
        _, r = self.start(data)
        self.admin_post(f"/admin/import/chunk?id={r['id']}&offset=0", data,
                        "application/octet-stream")
        st, d = self.admin_post("/admin/import/commit", {"id": r["id"]})
        self.assertEqual(st, 400)
        self.assertEqual(self.server_rows(), [])

    def test_incomplete_upload_not_committed(self):
        data = b"c" * 3000
        _, r = self.start(data)
        self.admin_post(f"/admin/import/chunk?id={r['id']}&offset=0", data[:10],
                        "application/octet-stream")
        st, d = self.admin_post("/admin/import/commit", {"id": r["id"]})
        self.assertEqual((st, d["received"]), (409, 10))

    def test_another_clients_upload_is_invisible(self):
        data = b"d" * 300
        _, r = self.start(data)
        _, other = self.auth.create_static("desktop", ADMIN)
        st, _ = self.admin_post(f"/admin/import/chunk?id={r['id']}&offset=0", data,
                                "application/octet-stream", token=other)
        self.assertEqual(st, 404)
        st, _ = self.admin_post("/admin/import/commit", {"id": r["id"]}, token=other)
        self.assertEqual(st, 404)

    def test_bad_ids_and_sizes(self):
        st, _ = self.admin_post("/admin/import/start", {"size": 0, "sha256": "0" * 64})
        self.assertEqual(st, 400)
        st, _ = self.admin_post("/admin/import/start", {"size": 10, "sha256": "zz"})
        self.assertEqual(st, 400)
        st, _ = self.admin_post("/admin/import/chunk?id=../../auth&offset=0", b"x",
                                "application/octet-stream")
        self.assertEqual(st, 404)

    def test_no_token_no_import(self):
        st, _, _ = call("POST", self.base + "/admin/import/start",
                        {"size": 10, "sha256": "0" * 64})
        self.assertEqual(st, 401)

    def test_imports_are_logged_without_content(self):
        self.push()
        import time
        for _ in range(50):
            text = self.hub.log_path.read_text() if self.hub.log_path.exists() else ""
            if '"commit"' in text:
                break
            time.sleep(0.05)
        self.assertIn('"import": "commit"', text)
        self.assertNotIn("widgets", text)


class TestTransport(unittest.TestCase):
    def test_plain_http_off_box_refused(self):
        with self.assertRaises(PushError):
            check_transport("http://192.168.1.20:8765")
        check_transport("http://192.168.1.20:8765", insecure_lan=True)
        check_transport("http://127.0.0.1:8765")
        check_transport("https://memory.example.com")

    def test_unreachable_server_gives_up_cleanly(self):
        with tempfile.TemporaryDirectory() as d:
            s = MemoryStore(db_path=str(Path(d) / "x.db"))
            s.store("a fact", "d")
            try:
                with self.assertRaisesRegex(PushError, "unreachable"):
                    push(s.conn, "http://127.0.0.1:9", "fdb_x", work_dir=Path(d),
                         sleep=_no_sleep)
                self.assertEqual(list(Path(d).glob("fornixdb-push-*")), [])
            finally:
                s.close()

    def test_token_from_env_or_file(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "tok"
            f.write_text("fdb_file\n")
            self.assertEqual(pushmod.read_token(str(f)), "fdb_file")
        old = os.environ.pop("FORNIXDB_TOKEN", None)
        try:
            with self.assertRaises(PushError):
                pushmod.read_token()
            os.environ["FORNIXDB_TOKEN"] = "fdb_env"
            self.assertEqual(pushmod.read_token(), "fdb_env")
        finally:
            os.environ.pop("FORNIXDB_TOKEN", None)
            if old is not None:
                os.environ["FORNIXDB_TOKEN"] = old


if __name__ == "__main__":
    unittest.main()
