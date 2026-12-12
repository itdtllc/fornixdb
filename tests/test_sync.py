"""Local-first sync, end to end over real HTTP on a loopback port: every
machine keeps its own full store, writes and recall stay local (offline is
normal), and `sync` brings two machines and a server into step both ways
without ever storing a memory twice. A store that never syncs is untouched."""

import contextlib
import io
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import sync as sy
from fornixdb.adapters.mcp_http import Hub, make_server
from fornixdb.auth import AuthStore
from fornixdb.cli import main as cli_main
from fornixdb.core import MemoryStore


def gists(store, live_only=False):
    q = "SELECT gist FROM memory" + (" WHERE superseded_by IS NULL" if live_only else "")
    return sorted(r[0] for r in store.conn.execute(q))


class SyncCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self._env = {k: os.environ.get(k) for k in ("FORNIXDB_HOME", "FORNIXDB_SYNC_CONFIG",
                                                     "FORNIXDB_SYNC")}
        os.environ["FORNIXDB_HOME"] = str(self.d / "home")
        os.environ.pop("FORNIXDB_SYNC_CONFIG", None)
        os.environ.pop("FORNIXDB_SYNC", None)
        self.server_db = str(self.d / "server" / "fornix.db")
        Path(self.server_db).parent.mkdir()
        MemoryStore(db_path=self.server_db).close()
        self.auth = AuthStore(self.d / "server" / "auth.db")
        self.auth.init_owner("correct horse battery", "http://127.0.0.1:0")
        self.hub = Hub(self.server_db, self.auth, shared=False,
                       limits={"mcp": (1000.0, 1000)})
        self.srv = make_server(self.hub, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.auth.set("public_url", self.url)
        self.hub.allowed_origins = {self.url}
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.stores = {}

    def tearDown(self):
        for s in self.stores.values():
            s.close()
        self.srv.shutdown()
        self.srv.server_close()
        self.hub.close()
        self.auth.close()
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    MODE = "both"

    def machine(self, name, scope="memory.read memory.write", mode=None):
        path = self.d / name / "fornix.db"
        path.parent.mkdir(exist_ok=True)
        st = MemoryStore(db_path=str(path))
        self.stores[name] = st
        _, tok = self.auth.create_static(name, scope)
        sy.save(path, self.url, tok, mode=mode or self.MODE)
        sy.enable_journal(st.conn)
        return st

    def sync(self, name):
        st = self.stores[name]
        return sy.run(st.conn, sy.load(st._db_path), work_dir=Path(st._db_path).parent)

    def server(self):
        return MemoryStore(db_path=self.server_db)


class TestLocalOnlyIsUntouched(SyncCase):
    def test_a_store_that_never_syncs_gains_nothing(self):
        path = self.d / "solo" / "fornix.db"
        path.parent.mkdir()
        with MemoryStore(db_path=str(path)) as st:
            st.store("just local")
            self.assertFalse(sy.has_journal(st.conn))
            self.assertFalse(sy.maybe_background(str(path), st.conn, force=True))
            self.assertIsNone(sy.load(path))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli_main(["--db", str(path), "sync", "status"])
        self.assertEqual(rc, 0)
        self.assertIn("not syncing (local only)", out.getvalue())
        self.assertFalse((self.d / "home" / "sync.json").exists())


class TestTwoMachines(SyncCase):
    def test_memories_flow_both_ways_and_are_never_doubled(self):
        a, b = self.machine("laptop"), self.machine("desktop")
        a.store("laptop fact one")
        a.store("laptop fact two", topics=["alpha"])
        b.store("desktop fact")
        self.sync("laptop")
        self.sync("desktop")
        self.sync("laptop")
        want = ["desktop fact", "laptop fact one", "laptop fact two"]
        self.assertEqual(gists(a), want)
        self.assertEqual(gists(b), want)
        with self.server() as s:
            self.assertEqual(gists(s), want)
            w = dict(s.conn.execute("SELECT gist, writer FROM memory"))
            self.assertEqual(w["laptop fact one"], "laptop")       # stamped by token
            self.assertEqual(w["desktop fact"], "desktop")
        for _ in range(2):                                          # idempotent
            self.sync("laptop")
            self.sync("desktop")
        self.assertEqual(gists(a), want)
        self.assertEqual(gists(b), want)
        tid = b.conn.execute("SELECT id FROM memory WHERE gist = 'laptop fact two'"
                             ).fetchone()[0]
        self.assertIn("alpha", [r[0] for r in b.conn.execute(
            "SELECT tp.name FROM memory_topic mt JOIN topic tp ON tp.id = mt.topic_id "
            "WHERE mt.memory_id = ?", (tid,))])

    def test_fetched_rows_are_not_sent_back(self):
        a, b = self.machine("laptop"), self.machine("desktop")
        a.store("from the laptop")
        self.sync("laptop")
        r = self.sync("desktop")
        self.assertEqual(r["inserted"], 1)
        self.assertEqual(sy.status(b.conn, b._db_path)["pending"], 0)

    def test_a_supersede_on_one_machine_reaches_the_other(self):
        a, b = self.machine("laptop"), self.machine("desktop")
        old = a.store("the meeting is on Tuesday")
        self.sync("laptop")
        self.sync("desktop")
        bold = b.conn.execute("SELECT id FROM memory WHERE gist = ?",
                              ("the meeting is on Tuesday",)).fetchone()[0]
        new = b.store("the meeting moved to Wednesday")
        b.supersede(bold, new)
        self.sync("desktop")
        self.sync("laptop")
        self.assertEqual(gists(a, live_only=True), ["the meeting moved to Wednesday"])
        r = a.conn.execute("SELECT m2.gist FROM memory m1 JOIN memory m2 "
                           "ON m2.id = m1.superseded_by WHERE m1.id = ?", (old,)).fetchone()
        self.assertEqual(r[0], "the meeting moved to Wednesday")
        with self.server() as s:
            self.assertEqual(gists(s, live_only=True), ["the meeting moved to Wednesday"])

    def test_links_travel(self):
        a, b = self.machine("laptop"), self.machine("desktop")
        x, y = a.store("cause"), a.store("effect")
        self.sync("laptop")
        a.link(x, y, "relates")                     # linked AFTER the first sync
        self.sync("laptop")
        self.sync("desktop")
        n = b.conn.execute("SELECT COUNT(*) FROM memory_link l JOIN memory m1 "
                           "ON m1.id = l.memory_id JOIN memory m2 ON m2.id = l.related_id "
                           "WHERE m1.gist = 'cause' AND m2.gist = 'effect'").fetchone()[0]
        self.assertEqual(n, 1)

    def test_offline_is_normal_and_the_next_sync_catches_up(self):
        a, b = self.machine("laptop"), self.machine("desktop")
        live = sy.load(a._db_path)
        dead = dict(live, url="http://127.0.0.1:9")          # nothing listens there
        a.store("written on the plane")
        self.assertEqual(gists(a), ["written on the plane"])  # local write: fine
        with self.assertRaises(sy.SyncError):
            sy.run(a.conn, dead, work_dir=Path(a._db_path).parent)
        self.assertEqual(sy.status(a.conn, a._db_path)["pending"], 1)
        self.sync("laptop")
        self.sync("desktop")
        self.assertEqual(gists(b), ["written on the plane"])

    def test_existing_store_is_sent_whole_on_first_sync(self):
        path = self.d / "old" / "fornix.db"
        path.parent.mkdir()
        with MemoryStore(db_path=str(path)) as st:
            for i in range(5):
                st.store(f"from before sync {i}")
        st = MemoryStore(db_path=str(path))
        self.stores["old"] = st
        _, tok = self.auth.create_static("old", "memory.read memory.write")
        sy.save(path, self.url, tok)
        self.assertEqual(sy.enable_journal(st.conn), 5)
        self.assertEqual(sy.enable_journal(st.conn), 0)       # already on
        r = self.sync("old")
        self.assertEqual(r["sent"], 5)
        with self.server() as s:
            self.assertEqual(len(gists(s)), 5)

    def test_a_copy_of_the_servers_store_is_refused(self):
        clone = self.d / "clone" / "fornix.db"
        clone.parent.mkdir()
        with MemoryStore(db_path=self.server_db) as s:
            s.store("seed")
            from fornixdb.merge import store_uuid
            store_uuid(s.conn)
        shutil.copy(self.server_db, clone)
        st = MemoryStore(db_path=str(clone))
        self.stores["clone"] = st
        _, tok = self.auth.create_static("clone", "memory.read memory.write")
        sy.save(clone, self.url, tok)
        sy.enable_journal(st.conn)
        with self.assertRaises(sy.SyncError) as cm:
            self.sync("clone")
        self.assertIn("same identity", str(cm.exception))

    def test_a_read_only_token_cannot_send(self):
        a = self.machine("viewer", scope="memory.read")
        a.store("try to send")
        with self.assertRaises(sy.SyncError) as cm:
            self.sync("viewer")
        self.assertIn("memory.write", str(cm.exception))


class TestPushOnly(SyncCase):
    """The default: memories go up, other machines' never come down, and only a
    correction to something this store holds does."""
    MODE = "push"

    def server_id(self, gist):
        with self.server() as s:
            return s.conn.execute("SELECT id FROM memory WHERE gist = ?",
                                  (gist,)).fetchone()[0]

    def test_memories_go_up_and_nobody_elses_come_down(self):
        a, b = self.machine("laptop"), self.machine("desktop")
        a.store("laptop fact")
        b.store("desktop secret")
        with self.server() as s:
            s.store("web connector note")
        for _ in range(2):
            self.sync("laptop")
            self.sync("desktop")
        self.assertEqual(gists(a), ["laptop fact"])
        self.assertEqual(gists(b), ["desktop secret"])
        with self.server() as s:
            self.assertEqual(gists(s), ["desktop secret", "laptop fact",
                                        "web connector note"])

    def test_a_correction_comes_back_with_its_replacement_only(self):
        a = self.machine("laptop")
        old = a.store("the meeting is on Tuesday", name="meeting")
        self.sync("laptop")
        with self.server() as s:
            other = s.store("an unrelated note elsewhere")
            mid = self.server_id("the meeting is on Tuesday")
            # two steps, so the replacement was itself replaced before the sync
            w = s.store("the meeting moved to Wednesday")
            s.supersede(mid, w)
            t = s.store("the meeting moved to Thursday")
            s.supersede(w, t)
            s.link(t, other, "relates")
        r = self.sync("laptop")
        self.assertEqual(r["corrected"], 2)
        self.assertEqual(gists(a, live_only=True), ["the meeting moved to Thursday"])
        self.assertNotIn("an unrelated note elsewhere", gists(a))
        # the name follows the new version, and the history still reads
        self.assertEqual(a.conn.execute("SELECT gist FROM memory WHERE name = 'meeting'"
                                        ).fetchone()[0], "the meeting moved to Thursday")
        self.assertIsNotNone(a.conn.execute("SELECT superseded_by FROM memory WHERE id = ?",
                                            (old,)).fetchone()[0])
        self.assertEqual(sy.status(a.conn, a._db_path)["pending"], 0)
        self.assertEqual(self.sync("laptop")["corrected"], 0)
        # a later change to the replacement, a row this machine never wrote
        with self.server() as s:
            f = s.store("the meeting is cancelled")
            s.supersede(self.server_id("the meeting moved to Thursday"), f)
        self.sync("laptop")
        self.assertEqual(gists(a, live_only=True), ["the meeting is cancelled"])

    def test_a_row_edited_in_place_is_corrected_not_doubled(self):
        a = self.machine("laptop")
        old = a.store("the port is 80")
        self.sync("laptop")
        a.conn.execute("UPDATE memory SET gist = 'the port is 80 (http)' WHERE id = ?", (old,))
        a.conn.commit()
        with self.server() as s:
            n = s.store("the port is 443")
            s.supersede(self.server_id("the port is 80"), n)
        self.sync("laptop")
        self.assertEqual(gists(a), ["the port is 443", "the port is 80 (http)"])
        self.assertEqual(gists(a, live_only=True), ["the port is 443"])

    def test_this_machines_own_supersede_does_not_echo(self):
        a = self.machine("laptop")
        x, y = a.store("v1"), a.store("v2")
        a.supersede(x, y)
        r = self.sync("laptop")
        self.assertEqual((r["corrected"], r["inserted"]), (0, 0))
        self.assertEqual(gists(a), ["v1", "v2"])

    def test_corrections_page_and_resume(self):
        a = self.machine("laptop")
        for i in range(5):
            a.store(f"old {i}")
        self.sync("laptop")
        with self.server() as s:
            for i in range(5):
                s.supersede(self.server_id(f"old {i}"), s.store(f"new {i}"))
        real, sy.PULL_PAGE = sy.PULL_PAGE, 2
        try:
            r = self.sync("laptop")
        finally:
            sy.PULL_PAGE = real
        self.assertEqual((r["pages"], r["corrected"]), (3, 5))
        self.assertEqual(gists(a, live_only=True), [f"new {i}" for i in range(5)])

    def test_a_page_with_rows_it_has_no_claim_to_adds_none_of_them(self):
        a = self.machine("laptop")
        a.store("mine")
        self.sync("laptop")
        with self.server() as s:
            s.store("not yours")
            from fornixdb.merge import store_uuid
            page = self.d / "page.db"
            sy.build_delta(s.conn, [r[0] for r in s.conn.execute("SELECT id FROM memory")],
                           page)
            uid = store_uuid(s.conn)
        r = sy.apply_corrections(a.conn, page, uid, label="server")
        self.assertEqual(r, {"corrected": 0, "inserted": 0})
        self.assertEqual(gists(a), ["mine"])

    def test_switching_modes(self):
        a, b = self.machine("laptop"), self.machine("desktop", mode="both")
        a.store("laptop fact")
        self.sync("laptop")
        self.sync("desktop")
        self.assertEqual(gists(b), ["laptop fact"])
        # two-way -> push: what it has stays, and is still corrected; nothing new
        self.assertTrue(sy.set_mode(b._db_path, b.conn, "push"))
        with self.server() as s:
            s.supersede(self.server_id("laptop fact"), s.store("laptop fact, revised"))
            s.store("new elsewhere")
        self.sync("desktop")
        self.assertEqual(gists(b), ["laptop fact", "laptop fact, revised"])
        self.assertEqual(gists(b, live_only=True), ["laptop fact, revised"])
        # push -> two-way: everything it was spared arrives, once
        sy.set_mode(b._db_path, b.conn, "both")
        for _ in range(2):
            self.sync("desktop")
        self.assertEqual(gists(b), ["laptop fact", "laptop fact, revised", "new elsewhere"])

    def test_an_older_server_still_takes_the_push_and_sends_nothing(self):
        a = self.machine("laptop")
        a.store("goes up")
        with self.server() as s:
            s.store("stays there")
        real = self.hub.sync_info
        self.hub.sync_info = lambda: {k: v for k, v in real().items() if k != "features"}
        r = self.sync("laptop")
        self.assertTrue(r["old_server"])
        self.assertEqual((r["sent"], gists(a)), (1, ["goes up"]))

    def test_the_server_refuses_a_malformed_corrections_request(self):
        a = self.machine("laptop")
        cli = sy._client(sy.load(a._db_path))
        for body in ({}, {"store": ""}, {"store": "x", "held": "1"},
                     {"store": "x", "held": ["1 OR 1"]}):
            with self.assertRaises(sy.SyncError):
                cli.get("/sync/corrections", body, raw=True)

    def test_settings_from_before_modes_existed_stay_two_way(self):
        a = self.machine("laptop")
        import json
        p = sy.config_path()
        d = json.loads(p.read_text())
        for v in d.values():
            del v["mode"]
        p.write_text(json.dumps(d))
        with self.server() as s:
            s.store("from elsewhere")
        self.assertEqual(sy.status(a.conn, a._db_path)["mode"], "both")
        self.sync("laptop")
        self.assertEqual(gists(a), ["from elsewhere"])


class TestHostedRecall(SyncCase):
    MODE = "push"

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli_main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_recall_show_and_timeline_ask_the_server_and_store_nothing_here(self):
        a = self.machine("laptop")
        with self.server() as s:
            mid = s.store("the gasket order ships Friday", "detail lives there")
        db = ("--db", str(a._db_path), "--no-shared")
        rc, out, err = self.cli(*db, "recall", "gasket order")
        self.assertNotIn("ships Friday", out)
        self.assertIn("recall --hosted", err)              # points at the server
        rc, out, _ = self.cli(*db, "recall", "--hosted", "gasket order")
        self.assertEqual(rc, 0)
        self.assertIn("ships Friday", out)
        self.assertIn("detail lives there", self.cli(*db, "show", str(mid), "--hosted")[1])
        self.assertIn("ships Friday", self.cli(*db, "timeline", "today", "--hosted")[1])
        self.assertEqual(gists(a), [])

    def test_the_pointer_appears_only_in_push_mode(self):
        a, b = self.machine("laptop"), self.machine("desktop", mode="both")
        self.assertIn("--hosted", sy.hosted_hint(a.conn))
        self.assertIsNone(sy.hosted_hint(b.conn))
        self.assertIn("--hosted", self.cli("--db", str(a._db_path), "--no-shared",
                                           "brief")[1])

    def test_without_a_server_it_says_so(self):
        path = self.d / "solo.db"
        MemoryStore(db_path=str(path)).close()
        rc, out, err = self.cli("--db", str(path), "recall", "--hosted", "x")
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("sync set", err)


class TestPaging(SyncCase):
    def test_a_row_first_seen_as_a_reference_still_gets_its_vectors(self):
        a, b = self.machine("laptop"), self.machine("desktop")
        x = a.store("old plan")
        y = a.store("new plan")
        a.supersede(x, y)
        a.conn.execute("INSERT INTO embedding(memory_id, chunk, model, dim, vector) "
                       "VALUES (?, 0, 'test-model', 2, ?)", (y, b"\x00" * 8))
        a.conn.commit()
        self.sync("laptop")
        real = sy.PULL_PAGE
        sy.PULL_PAGE = 1            # 'new plan' arrives first as old plan's target
        try:
            r = self.sync("desktop")
        finally:
            sy.PULL_PAGE = real
        self.assertGreater(r["pages"], 1)
        n = b.conn.execute("SELECT COUNT(*) FROM embedding e JOIN memory m "
                           "ON m.id = e.memory_id WHERE m.gist = 'new plan'").fetchone()[0]
        self.assertEqual(n, 1)
        self.assertEqual(gists(b, live_only=True), ["new plan"])


class TestMcpClientAndMachines(SyncCase):
    """A connector with no local store (a web client) writes over MCP; the
    machines fetch its memories at their next sync."""

    def test_a_server_side_write_reaches_every_machine(self):
        a = self.machine("laptop")
        with self.server() as s:
            s.store("written by a web connector")
        self.sync("laptop")
        self.assertEqual(gists(a), ["written by a web connector"])


class TestSyncCli(SyncCase):
    def cli(self, path, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = cli_main(["--db", str(path), "sync", *argv])
        return rc, out.getvalue()

    def test_set_now_status_off(self):
        path = self.d / "cli" / "fornix.db"
        path.parent.mkdir()
        with MemoryStore(db_path=str(path)) as st:
            st.store("cli memory")
        _, tok = self.auth.create_static("cli", "memory.read memory.write")
        tf = self.d / "tok"
        tf.write_text(tok)
        rc, out = self.cli(path, "set", "--to", self.url, "--token-file", str(tf))
        self.assertEqual(rc, 0, out)
        self.assertIn("1 existing memories are queued", out)
        self.assertNotIn(tok, (self.d / "cli" / "fornix.db").read_bytes().decode("latin1"))
        rc, out = self.cli(path)
        self.assertEqual(rc, 0, out)
        self.assertIn("sent 1", out)
        rc, out = self.cli(path, "status")
        self.assertIn("waiting to send: 0", out)
        rc, out = self.cli(path, "off")
        self.assertIn("no longer syncs", out)
        with MemoryStore(db_path=str(path)) as st:
            self.assertFalse(sy.has_journal(st.conn))
            self.assertEqual(gists(st), ["cli memory"])        # kept everything

    def test_set_defaults_to_push_and_the_mode_can_be_changed_alone(self):
        path = self.d / "m" / "fornix.db"
        path.parent.mkdir()
        MemoryStore(db_path=str(path)).close()
        _, tok = self.auth.create_static("m", "memory.read memory.write")
        tf = self.d / "tok"
        tf.write_text(tok)
        to = ("set", "--to", self.url, "--token-file", str(tf))
        rc, out = self.cli(path, *to)
        self.assertEqual(rc, 0, out)
        self.assertIn("push only", out)
        self.assertEqual(self.cli(path, "set", "--two-way")[0], 0)
        self.assertIn("two-way", self.cli(path, "status")[1])
        self.assertEqual(self.cli(path, *to)[0], 0)        # a new token keeps the mode
        self.assertEqual(sy.mode(sy.load(path)), "both")
        self.assertEqual(sy.load(path)["token"], tok)
        self.assertEqual(self.cli(path, "set", "--push-only")[0], 0)
        self.assertEqual(sy.mode(sy.load(path)), "push")
        self.assertEqual(self.cli(path, "set")[0], 2)

    def test_a_failed_sync_is_recorded_not_raised(self):
        path = self.d / "cli2" / "fornix.db"
        path.parent.mkdir()
        MemoryStore(db_path=str(path)).close()
        _, tok = self.auth.create_static("cli2")
        sy.save(path, "http://127.0.0.1:9", tok)
        with MemoryStore(db_path=str(path)) as st:
            sy.enable_journal(st.conn)
        rc, out = self.cli(path, "--quiet")
        self.assertEqual((rc, out), (1, ""))
        rc, out = self.cli(path, "status")
        self.assertIn("last error:", out)


if __name__ == "__main__":
    unittest.main()
