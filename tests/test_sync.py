"""Local-first sync, end to end over real HTTP on a loopback port: every
machine keeps its own full store, writes and recall stay local (offline is
normal), and `sync` brings two machines and a server into step both ways
without ever storing a memory twice. A store that never syncs is untouched."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import contextlib
import io
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import sync as sy
from fornixdb.adapters.mcp_http import Hub, make_server
from fornixdb.auth import AuthStore, Principal
from fornixdb.cli import main as cli_main
from fornixdb.core import MemoryStore


def gists(store, live_only=False):
    q = "SELECT gist FROM memory" + (" WHERE superseded_by IS NULL" if live_only else "")
    return sorted(r[0] for r in store.conn.execute(q))


def vouch(page, *ids):
    """Mark rows of a page as recorded by the server as an assistant's."""
    d = sqlite3.connect(str(page))
    with d:
        d.execute("CREATE TABLE sync_verdict (memory_id INTEGER PRIMARY KEY, why TEXT)")
        d.execute("CREATE TABLE sync_newer (memory_id INTEGER PRIMARY KEY)")
        d.executemany("INSERT INTO sync_verdict VALUES (?, 'sender')", [(i,) for i in ids])
    d.close()


class SyncCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self._env = {k: os.environ.get(k) for k in (
            "FORNIXDB_HOME", "FORNIXDB_SYNC_CONFIG", "FORNIXDB_SYNC", "FORNIXDB_SHARED_DB",
            "FORNIXDB_REGISTRY", "FORNIXDB_TIMER", "FORNIXDB_BACKGROUND_SYNC",
            "CLAUDE_CONFIG_DIR")}
        os.environ["FORNIXDB_HOME"] = str(self.d / "home")
        # its own shared tier, store list and host files, also when this case is
        # run without conftest.py (plain unittest): a sync moves the shared
        # tier's registry up to the test server, and it must never be the real one
        tmp = os.path.realpath(tempfile.gettempdir())
        if not os.path.realpath(os.environ.get("FORNIXDB_SHARED_DB") or "/").startswith(tmp):
            os.environ["FORNIXDB_SHARED_DB"] = str(self.d / "home" / "fornix-shared.db")
        # (conftest.py sets these for the whole run; plain unittest does not)
        os.environ.setdefault("FORNIXDB_REGISTRY", str(self.d / "home" / "fornix-stores.json"))
        os.environ.setdefault("CLAUDE_CONFIG_DIR", str(self.d / "home" / "claude-config"))
        os.environ.setdefault("FORNIXDB_TIMER", "off")
        os.environ.setdefault("FORNIXDB_BACKGROUND_SYNC", "off")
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
        threading.Thread(target=self.srv.serve_forever, args=(0.02,),
                         daemon=True).start()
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

    def web(self, name="Web Assistant"):
        """An assistant connected through the owner's login page."""
        return self.hub.mcp_for(Principal(
            "c-" + name, name, frozenset({"memory.read", "memory.write"}), "oauth"))

    def said(self, content, topics=(), name="Web Assistant", title=""):
        """Save through a connector; the new memory's id on the server."""
        out = self.web(name).remember(title, content, topics=list(topics))
        return int(re.match(r"stored #(\d+)", out).group(1))


class TestBackgroundSyncSwitch(unittest.TestCase):
    def test_off_never_starts_a_process(self):
        with mock.patch.dict(os.environ, {"FORNIXDB_BACKGROUND_SYNC": "off"}), \
                mock.patch.object(sy, "load", return_value={"url": "x"}), \
                mock.patch.object(sy.subprocess, "Popen") as popen:
            self.assertFalse(sy.spawn_background("/nowhere/fornix.db"))
        popen.assert_not_called()

    def test_otherwise_it_starts_one(self):
        with mock.patch.dict(os.environ, {"FORNIXDB_BACKGROUND_SYNC": ""}), \
                mock.patch.object(sy, "load", return_value={"url": "x"}), \
                mock.patch.object(sy.subprocess, "Popen") as popen:
            self.assertTrue(sy.spawn_background("/nowhere/fornix.db"))
        popen.assert_called_once()

    def test_on_windows_it_opens_no_window(self):
        flags = sy._apart(True)["creationflags"]
        self.assertTrue(flags & 0x8000000)          # CREATE_NO_WINDOW
        self.assertFalse(flags & 0x8)               # DETACHED_PROCESS would cancel it
        self.assertEqual(sy._apart(False), {"start_new_session": True})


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


class TestServerPutBack(SyncCase):
    """The server's store goes back to a backup; the computers sync on."""

    def copy(self, src, dest):
        a, b = sqlite3.connect(src), sqlite3.connect(dest)
        a.backup(b)
        a.close()
        b.close()

    def lose(self, name, mode, written):
        """note one | backup | two more | restore, `written` rows on the server."""
        st = self.machine(name, mode=mode)
        st.store("note one")
        self.assertFalse(self.sync(name)["server_restored"])
        self.copy(self.server_db, self.d / "copy.db")
        st.store("tax deadline is April 15")
        st.store("garage code is 4411")
        self.sync(name)
        self.copy(self.d / "copy.db", self.server_db)
        with self.server() as s:
            for n in range(written):
                s.store(f"plumber comes, {n}", recorded_time="2036-01-01T10:00:00")
        return st

    def test_both_sides_get_what_the_backup_missed(self):
        for n, written in enumerate((0, 1, 2, 9)):     # its journal ends before, at or after ours
            with self.subTest(written=written):
                st = self.lose(f"laptop{n}", "both", written)
                self.assertTrue(self.sync(f"laptop{n}")["server_restored"])
                with self.server() as s:
                    self.assertEqual(gists(s), gists(st))
                    self.assertIn("tax deadline is April 15", gists(s))
                    self.assertEqual(len(gists(s)), 3 + written)
                self.assertFalse(self.sync(f"laptop{n}")["server_restored"])
                self.assertEqual(self.sync(f"laptop{n}")["sent"], 0)
                with self.server() as s:
                    s.conn.execute("DELETE FROM memory")
                    s.conn.commit()

    def test_a_computer_that_only_sends(self):
        st = self.lose("laptop", "push", 2)
        self.assertTrue(self.sync("laptop")["server_restored"])
        with self.server() as s:
            self.assertEqual(len(gists(s)), 5)
            tax = s.recall("tax deadline", embedder=False)[0]["id"]
            s.tombstone(tax)
        self.assertEqual(len(gists(st)), 3)
        self.sync("laptop")
        self.assertEqual(st.recall("tax deadline", embedder=False), [])
        self.assertFalse(self.sync("laptop")["server_restored"])

    def test_a_computer_that_only_sends_goes_back_itself(self):
        """Its notes since the backup are on the server; new ones that get the
        same numbers don't touch them, and one two-way sync brings them back."""
        st = self.machine("laptop", mode="push")
        st.store("note one")
        self.sync("laptop")
        self.copy(st._db_path, self.d / "copy.db")
        lost = [st.store(g) for g in ("tax deadline is April 15", "garage code is 4411")]
        self.sync("laptop")
        self.copy(self.d / "copy.db", st._db_path)
        new = st.store("dentist on Friday", recorded_time="2036-01-01T10:00:00")
        self.assertEqual(new, lost[0])
        self.sync("laptop")
        self.assertEqual(st.supersede(new, st.store(
            "dentist on Monday", recorded_time="2036-01-01T10:05:00")), None)
        self.sync("laptop")
        kept = ["dentist on Monday", "garage code is 4411", "note one",
                "tax deadline is April 15"]

        def live(s):
            return sorted(r[0] for r in s.conn.execute(
                "SELECT gist FROM memory WHERE superseded_time IS NULL"))
        with self.server() as s:
            self.assertEqual(live(s), kept)
        self.assertEqual(live(st), ["dentist on Monday", "note one"])
        with contextlib.redirect_stdout(io.StringIO()):
            for switch in ("--two-way", "--push-only"):
                self.assertEqual(cli_main(["--db", st._db_path, "sync", "set", switch]), 0)
                self.sync("laptop")
                self.assertEqual(live(st), kept)
        with self.server() as s:
            self.assertEqual(live(s), kept)

    def test_a_number_used_again_is_no_restore(self):
        for mode in ("both", "push"):
            st = self.machine(mode, mode=mode)
            st.store(f"note {mode}")
            self.sync(mode)
            with self.server() as s:
                i = s.store(f"a mistake {mode}")
                s.tombstone(i)
            self.sync(mode)
            with self.server() as s:
                s.conn.execute("DELETE FROM memory WHERE id = ?", (i,))
                s.conn.commit()
                self.assertEqual(s.store(f"the right one {mode}",
                                         recorded_time="2036-01-01T10:00:00"), i)
            r = self.sync(mode)
            self.assertEqual((r["server_restored"], r["sent"]), (False, 0), mode)

    def test_a_server_that_sends_its_journal_on(self):
        self.machine("laptop").store("note one")
        self.sync("laptop")
        with self.server() as s:                    # as its own upload leaves it
            s.conn.execute("DELETE FROM sync_journal")
            s.conn.commit()
        self.assertFalse(self.sync("laptop")["server_restored"])

    def test_the_fetch_failed_before_the_restore(self):
        for written in (0, 9):
            name = f"laptop{written}"
            st = self.machine(name)
            st.store(f"note one {written}")
            self.sync(name)
            self.copy(self.server_db, self.d / "copy.db")
            st.store(f"tax deadline {written}")
            page = self.hub.sync_page
            self.hub.sync_page = None
            with self.assertRaises(sy.SyncError):
                self.sync(name)
            self.hub.sync_page = page
            self.copy(self.d / "copy.db", self.server_db)
            with self.server() as s:
                for n in range(written):
                    s.store(f"plumber {n}", recorded_time="2036-01-01T10:00:00")
            self.assertTrue(self.sync(name)["server_restored"])
            with self.server() as s:
                self.assertIn(f"tax deadline {written}", gists(s))

    def test_pruning_and_older_servers_are_no_restore(self):
        st = self.machine("laptop")
        st.store("note one")
        self.sync("laptop")
        with self.server() as s:
            s.conn.execute("DELETE FROM memory")
            s.conn.commit()
        self.assertFalse(self.sync("laptop")["server_restored"])
        for journal in (None, {}, {"top": 10 ** 6, "mark": None}):
            self.assertFalse(sy._server_went_back(st.conn, journal, "3:abc"))


class TestSetUpAgain(SyncCase):
    def test_off_and_then_two_way_fetches_what_push_mode_left(self):
        """`sync off` forgets the mode, not how far the server was read."""
        desk, lap = self.machine("desktop", mode="push"), self.machine("laptop", mode="push")
        desk.store("written on the desktop")
        lap.store("written on the laptop")
        self.sync("desktop")
        self.sync("laptop")
        tok = self.d / "tok"
        tok.write_text(sy.load(lap._db_path)["token"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli_main(["--db", lap._db_path, "sync", "off"]), 0)
            self.assertEqual(cli_main(["--db", lap._db_path, "sync", "set", "--to", self.url,
                                       "--token-file", str(tok), "--two-way"]), 0)
        self.sync("laptop")
        self.assertEqual(gists(lap), ["written on the desktop", "written on the laptop"])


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


class TestAnIdleSyncWritesLittle(SyncCase):
    def test_a_sync_with_nothing_new_commits_once(self):
        """Each commit waits for the disk, which is slow on some computers."""
        for name, mode in (("laptop", "push"), ("desktop", "both")):
            a = self.machine(name, mode=mode)
            a.store("one from " + name)
            self.sync(name)
            self.sync(name)
            seen = []
            a.conn.set_trace_callback(seen.append)
            self.sync(name)
            a.conn.set_trace_callback(None)
            self.assertLessEqual(sum(s.startswith("COMMIT") for s in seen), 2, mode)
            self.assertIsNotNone(sy._meta(a.conn, "sync_last"))

    def test_an_open_transaction_is_still_closed(self):
        a = self.machine("laptop")
        sy._set_meta(a.conn, sync_inbox="x")
        a.conn.execute("INSERT INTO meta(key, value) VALUES ('other', '1')")
        sy._set_meta(a.conn, sync_inbox="x")
        self.assertFalse(a.conn.in_transaction)


class TestReplacementOverADroppedConnection(SyncCase):
    """`store --supersedes` made while the connection fails arrives on the
    server as a replacement, once, wherever the connection broke."""

    OLD, NEW = "the meeting is on Tuesday", "the meeting moved to Wednesday"

    def replace(self, name):
        st = self.stores[name]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = cli_main(["--db", str(st._db_path), "store", self.NEW,
                           "--supersedes", "meeting-day"])
        self.assertEqual(rc, 0, out.getvalue())

    def dropped(self, name, before):
        real = sy._upload

        def drop(*a, **k):
            if not before:
                real(*a, **k)
            raise sy.SyncError("connection dropped")
        with mock.patch.object(sy, "_upload", drop), self.assertRaises(sy.SyncError):
            self.sync(name)

    def arrived_once(self, store):
        self.assertEqual(gists(store), [self.OLD, self.NEW])
        self.assertEqual(gists(store, live_only=True), [self.NEW])
        rows = store.conn.execute(
            "SELECT o.gist, n.gist, o.superseded_time IS NOT NULL FROM memory o "
            "JOIN memory n ON n.id = o.superseded_by").fetchall()
        self.assertEqual([tuple(r) for r in rows], [(self.OLD, self.NEW, 1)])
        self.assertEqual(store.conn.execute(
            "SELECT COUNT(*) FROM memory_link WHERE relation = 'supersedes'").fetchone()[0], 1)

    def test_it_arrives_once(self):
        for mode in ("push", "both"):
            for old_is_there in (True, False):
                for before in (True, False):
                    with self.subTest(mode=mode, old_is_there=old_is_there, before=before):
                        if self.stores:                # a clean pair each time
                            self.tearDown()
                            self.setUp()
                        a = self.machine("laptop", mode=mode)
                        a.store(self.OLD, name="meeting-day")
                        if old_is_there:
                            self.sync("laptop")
                        self.replace("laptop")
                        self.dropped("laptop", before)
                        self.dropped("laptop", before)
                        self.sync("laptop")
                        self.sync("laptop")
                        self.arrived_once(a)
                        with self.server() as s:
                            self.arrived_once(s)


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
            w = self.said("the meeting moved to Wednesday")
            s.supersede(mid, w)
            t = self.said("the meeting moved to Thursday")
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
            f = self.said("the meeting is cancelled")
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
            n = self.said("the port is 443")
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
                s.supersede(self.server_id(f"old {i}"), self.said(f"new {i}"))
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
        self.assertEqual(r, {"corrected": 0, "inserted": 0, "delivered": 0, "arrived": []})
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
            s.supersede(self.server_id("laptop fact"), self.said("laptop fact, revised"))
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
        self.hub.sync_info = lambda *a: {k: v for k, v in real().items()
                                        if k not in ("features", "journal")}
        r = self.sync("laptop")
        self.assertTrue(r["old_server"])
        self.assertEqual((r["sent"], gists(a)), (1, ["goes up"]))

    def test_the_server_refuses_a_malformed_corrections_request(self):
        a = self.machine("laptop")
        cli = sy._client(sy.load(a._db_path))
        for body in ({}, {"store": ""}, {"store": "x", "held": "1"},
                     {"store": "x", "held": ["1 OR 1"]},
                     {"store": "x", "inbox": ["t"]},
                     {"store": "x", "inbox": {"topics": "t"}},
                     {"store": "x", "inbox": {"topics": [1]}},
                     {"store": "x", "inbox": {"from": ["w"]}}):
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


class ForgetCase(SyncCase):
    def live(self, store):
        return sorted(r[0] for r in store.conn.execute(
            "SELECT gist FROM memory WHERE superseded_time IS NULL"))

    def row(self, store, gist):
        return store.conn.execute("SELECT id FROM memory WHERE gist = ?", (gist,)).fetchone()[0]

    def old_journal(self, store):
        """The journal as 1.15.0 made it: blind to a forget."""
        with store.conn:
            store.conn.execute("DROP TRIGGER sync_j_supersede")
            store.conn.execute(
                "CREATE TRIGGER sync_j_supersede AFTER UPDATE OF superseded_by ON memory "
                "WHEN new.superseded_by IS NOT NULL BEGIN INSERT INTO "
                "sync_journal(memory_id, what) VALUES (new.id, 'supersede'); END")


class TestForgetPushOnly(ForgetCase):
    """Retired with nothing in its place: it has to travel like a correction."""
    MODE = "push"

    def test_forgotten_on_the_machine_is_forgotten_on_the_server(self):
        a = self.machine("laptop")
        mid = a.store("the old address")
        a.store("keep me")
        self.sync("laptop")
        a.tombstone(mid)
        self.assertEqual(self.sync("laptop")["sent"], 1)
        with self.server() as s:
            self.assertEqual(self.live(s), ["keep me"])
            self.assertEqual(len(gists(s)), 2)                # kept, only retired
        self.assertEqual(self.sync("laptop")["corrected"], 0)  # no echo
        self.assertEqual(sy.status(a.conn, a._db_path)["pending"], 0)

    def test_forgotten_on_the_server_is_forgotten_on_the_machine(self):
        a = self.machine("laptop")
        a.store("the old address")
        a.store("keep me")
        self.sync("laptop")
        with self.server() as s:
            s.tombstone(self.row(s, "the old address"))
            s.tombstone(s.store("never was on the laptop"))
        self.assertEqual(self.sync("laptop")["corrected"], 1)
        self.assertEqual(self.live(a), ["keep me"])
        self.assertEqual(gists(a), ["keep me", "the old address"])
        self.assertEqual(sy.status(a.conn, a._db_path)["pending"], 0)
        self.assertEqual(self.sync("laptop")["corrected"], 0)

    def test_a_note_forgotten_before_and_after_delivery(self):
        a = self.machine("laptop")
        with self.server() as s:
            s.tombstone(self.said("too late", ["for-laptop"]))
            self.said("delivered", ["for-laptop"])
        self.assertEqual(self.sync("laptop")["delivered"], 1)
        self.assertEqual(gists(a), ["delivered"])
        with self.server() as s:
            s.tombstone(self.row(s, "delivered"))
        self.sync("laptop")
        self.assertEqual(self.live(a), [])

    def test_what_was_forgotten_before_the_upgrade_catches_up(self):
        a = self.machine("laptop")
        for g in ("gone here", "gone there", "keep me"):
            a.store(g)
        self.sync("laptop")
        with a.conn:                                           # a 1.15.0 store
            a.conn.execute("DELETE FROM meta WHERE key = 'sync_forgets'")
        self.old_journal(a)
        a.tombstone(self.row(a, "gone here"))
        self.assertEqual(sy.status(a.conn, a._db_path)["pending"], 0)
        with self.server() as s:
            self.old_journal(s)
            s.tombstone(self.row(s, "gone there"))
            s.store("moves the cursor past it")
        self.sync("laptop")                                    # the server isn't upgraded
        with self.server() as s:
            sy.enable_journal(s.conn)                          # what the server does at start
        with a.conn:
            a.conn.execute("DELETE FROM meta WHERE key = 'sync_forgets'")
        self.sync("laptop")
        self.assertEqual(self.live(a), ["keep me"])
        with self.server() as s:
            self.assertEqual(self.live(s), ["keep me", "moves the cursor past it"])
        r = self.sync("laptop")
        self.assertEqual((r["sent"], r["corrected"]), (0, 0))

    def test_an_older_server_gets_them_once_it_is_upgraded(self):
        a = self.machine("laptop")
        mid = a.store("the old address")
        info = self.hub.sync_info
        self.hub.sync_info = lambda *a: {**info(), "journal": None,
                                        "features": ["corrections", "inbox"]}
        self.sync("laptop")
        a.tombstone(mid)
        self.sync("laptop")
        with self.server() as s, s.conn:                       # an old merge ignored it
            s.conn.execute("UPDATE memory SET superseded_time = NULL")
        self.hub.sync_info = info
        self.sync("laptop")
        with self.server() as s:
            self.assertEqual(self.live(s), [])

    def test_tidying_up_a_duplicate_keeps_the_other_copy(self):
        a = self.machine("laptop")
        when = "2026-01-02T03:04:05"
        x, y = (a.store("same words", event_time=when) for _ in range(2))
        self.sync("laptop")
        with self.server() as s:
            self.assertEqual(gists(s), ["same words"])         # one row for both
        a.tombstone(x)
        self.sync("laptop")
        with self.server() as s:
            self.assertEqual(self.live(s), ["same words"])
        self.assertEqual(self.live(a), ["same words"])


class TestForgetTwoWay(ForgetCase):
    def test_it_reaches_every_machine_and_frees_the_name(self):
        a, b = self.machine("laptop"), self.machine("desktop")
        mid = a.store("the port is 80", name="port")
        self.sync("laptop")
        self.sync("desktop")
        a.tombstone(mid)
        a.store("the service moved to another host entirely", name="port")
        for _ in range(2):
            self.sync("laptop")
            self.sync("desktop")
        want = ["the service moved to another host entirely"]
        with self.server() as s:
            for st in (a, b, s):
                self.assertEqual(self.live(st), want)
                self.assertEqual([r[0] for r in st.conn.execute(
                    "SELECT gist FROM memory WHERE name = 'port'")], want)

    def test_forgotten_in_one_place_and_replaced_in_another(self):
        a, b = self.machine("laptop"), self.machine("desktop")
        a.store("the meeting is on Tuesday")
        self.sync("laptop")
        self.sync("desktop")
        a.tombstone(self.row(a, "the meeting is on Tuesday"))
        b.supersede(self.row(b, "the meeting is on Tuesday"),
                    b.store("the meeting moved to Wednesday"))
        for _ in range(2):
            self.sync("laptop")
            self.sync("desktop")
        with self.server() as s:
            for st in (a, b, s):
                self.assertEqual(self.live(st), ["the meeting moved to Wednesday"])


class TestInbox(SyncCase):
    """Push-only, plus the notes another client addressed to this machine."""
    MODE = "push"

    def inbox(self, name, topics, writers=()):
        st = self.stores[name]
        c = sy.load(st._db_path)
        sy.save(st._db_path, c["url"], c["token"], mode="push",
                inbox={"topics": list(topics), "from": list(writers)})

    def note(self, gist, topics, writer="Web Assistant", **kw):
        return self.said(gist, topics, writer, kw.get("name", ""))

    def test_only_the_addressed_machine_gets_the_note(self):
        a, b = self.machine("laptop"), self.machine("desktop")
        self.inbox("laptop", ["For-Laptop"], ["web assistant", "ÉLAN"])
        self.inbox("desktop", ["for-desktop"], ["Web Assistant"])
        self.note("note for the laptop", ["for-laptop", "desktop"])
        self.note("note for both", ["for-laptop", "for-desktop"])
        self.note("about the laptop, for nobody", ["laptop"])
        self.note("someone else's", ["for-laptop"], writer="stranger")
        self.note("from a non-ASCII name", ["for-laptop"], writer="Élan")
        self.assertEqual(self.sync("laptop")["delivered"], 3)
        self.sync("desktop")
        self.assertEqual(gists(a), ["from a non-ASCII name", "note for both",
                                    "note for the laptop"])
        self.assertEqual(gists(b), ["note for both"])
        self.assertEqual({r[0] for r in a.conn.execute("SELECT writer FROM memory")},
                         {"Web Assistant", "Élan"})
        # once, and not sent back up
        r = self.sync("laptop")
        self.assertEqual((r["delivered"], r["sent"]), (0, 0))
        self.assertEqual(len(gists(a)), 3)

    def test_notes_left_before_the_inbox_was_set_arrive(self):
        a = self.machine("laptop")
        self.note("early note", ["for-mine"])
        self.sync("laptop")
        self.assertEqual(gists(a), [])
        self.inbox("laptop", ["for-mine"])
        self.sync("laptop")
        self.assertEqual(gists(a), ["early note"])

    def test_a_topic_added_later_does_not_deliver_and_an_update_does(self):
        a = self.machine("laptop")
        self.inbox("laptop", ["for-laptop"])
        mid = self.note("misfiled", ["misc"])
        self.sync("laptop")
        with self.server() as s:
            s.tag(mid, "for-laptop")          # anyone could: only the writer's count
        self.sync("laptop")
        self.assertEqual(gists(a), [])
        mid = self.note("v1", ["for-laptop"], name="handoff")
        self.sync("laptop")
        # the update no longer names the machine, which still holds v1
        self.note("v2", [], name="handoff")
        self.sync("laptop")
        self.assertEqual(gists(a, live_only=True), ["v2"])
        self.assertEqual(a.show("handoff")["gist"], "v2")

    def test_pages(self):
        a = self.machine("laptop")
        self.inbox("laptop", ["for-laptop"])
        for i in range(5):
            self.note(f"note {i}", ["for-laptop"])
        real, sy.PULL_PAGE = sy.PULL_PAGE, 2
        try:
            r = self.sync("laptop")
        finally:
            sy.PULL_PAGE = real
        self.assertGreater(r["pages"], 1)
        self.assertEqual(r["delivered"], 5)
        self.assertEqual(gists(a), [f"note {i}" for i in range(5)])

    def test_the_machine_checks_what_the_server_sends(self):
        a = self.machine("laptop")
        self.note("wanted", ["for-laptop"])
        self.note("not wanted", ["other"])
        self.note("wrong writer", ["for-laptop"], writer="stranger")
        from fornixdb.merge import store_uuid
        with self.server() as s:
            page = self.d / "page.db"
            sy.build_delta(s.conn, [1, 2, 3], page)
            vouch(page, 1, 2, 3)
            uid = store_uuid(s.conn)
        r = sy.apply_corrections(a.conn, page, uid, label="server", inbox=sy.clean_inbox(
            {"topics": ["for-laptop"], "from": ["Web Assistant"]}))
        self.assertEqual(r["delivered"], 1)
        self.assertEqual(gists(a), ["wanted"])

    def test_an_older_server_then_an_upgrade_loses_no_note(self):
        a = self.machine("laptop")
        self.inbox("laptop", ["for-laptop"])
        self.note("left while the server was old", ["for-laptop"])
        real = self.hub.sync_info
        self.hub.sync_info = lambda *a: {**real(), "journal": None, "features": ["corrections"]}
        self.assertTrue(self.sync("laptop")["old_inbox"])
        self.assertEqual(gists(a), [])
        self.hub.sync_info = real
        self.assertFalse(self.sync("laptop")["old_inbox"])
        self.assertEqual(gists(a), ["left while the server was old"])

    def test_a_mode_change_or_new_token_keeps_the_inbox(self):
        a = self.machine("laptop")
        self.inbox("laptop", ["for-laptop"], ["Web Assistant"])
        box = sy.inbox(sy.load(a._db_path))
        sy.set_mode(a._db_path, a.conn, "both")
        self.assertIsNone(sy.inbox(sy.load(a._db_path)))     # two-way needs none
        sy.set_mode(a._db_path, a.conn, "push")
        sy.save(a._db_path, self.url, "another", mode="push")
        self.assertEqual(sy.inbox(sy.load(a._db_path)), box)
        self.assertIn("for-laptop", sy.hosted_hint(a.conn))

    def test_a_client_can_list_the_inboxes_and_is_told_where_a_note_goes(self):
        a = self.machine("laptop")
        web, other = self.web("Web Assistant"), self.web("Other App")
        self.assertNotIn("inboxes", web.startup_context())
        self.assertEqual(web.remember("t0", "x", topics=["for-laptop"]).count("\n"), 0)
        self.inbox("laptop", ["for-laptop"], ["Web Assistant"])
        self.sync("laptop")
        self.assertIn("- for-laptop -> laptop, last synced", web.startup_context())
        self.assertNotIn("takes notes only from", web.startup_context())
        self.assertIn("takes notes only from web assistant; you are 'Other App'",
                      other.startup_context())
        self.assertIn("delivers this to laptop",
                      web.remember("t1", "hello", topics=["For-Laptop", "misc"]))
        self.assertIn("NOT delivered to laptop",
                      other.remember("t2", "hello again", topics=["for-laptop"]))
        self.assertIn("no computer has an inbox for 'for-lptop'",
                      web.remember("t3", "typo", topics=["for-lptop"]))
        self.sync("laptop")
        self.assertEqual(gists(a, live_only=True), ["hello", "x"])
        # an update says so too
        self.assertIn("delivers this", web.remember("t1", "hello 2", topics=["for-laptop"]))
        # turned off, or access revoked: no longer listed
        c = sy.load(a._db_path)
        sy.save(a._db_path, c["url"], c["token"], inbox={})
        self.sync("laptop")
        self.assertEqual(self.auth.inboxes(), [])
        self.inbox("laptop", ["for-laptop"])
        self.sync("laptop")
        self.assertEqual(len(self.auth.inboxes()), 1)
        sy.set_mode(a._db_path, a.conn, "both")
        self.sync("laptop")
        self.assertEqual(self.auth.inboxes(), [])
        sy.set_mode(a._db_path, a.conn, "push")
        self.sync("laptop")
        self.auth.revoke_client(self.auth.find_client("laptop")["client_id"])
        self.assertEqual(self.auth.inboxes(), [])

    def test_a_setting_from_1_14_is_kept_as_it_was(self):
        a = self.machine("laptop")
        self.inbox("laptop", ["for-mine"], ["Web Assistant"])
        self.assertEqual(sy.inbox(sy.load(a._db_path)),
                         {"topics": ["for-mine"], "from": ["web assistant"]})
        self.note("by hand", ["for-mine"])
        self.note("automatic", ["for-laptop"])
        self.sync("laptop")
        self.assertEqual(gists(a), ["by hand"])

    def test_cli(self):
        a = self.machine("laptop")

        def cli(*argv):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli_main(["--db", a._db_path, "sync", *argv])
            return rc, out.getvalue() + err.getvalue()
        self.assertIn("inbox: on", cli("status")[1])
        self.assertEqual(cli("set", "--inbox-from", "Web Assistant")[0], 2)   # no topic
        self.assertEqual(cli("set", "--inbox", "--inbox-from", "x")[0], 2)
        self.assertEqual(cli("set", "--two-way", "--inbox", "x")[0], 2)
        self.assertEqual(cli("--inbox", "x")[0], 2)
        self.assertEqual(cli("set", "--inbox", "for-laptop")[0], 0)
        self.assertEqual(cli("set", "--inbox-from", "Web Assistant")[0], 0)
        self.assertIn("topic for-laptop from web assistant", cli("status")[1])
        self.note("hello", ["for-laptop"])
        self.assertIn("1 new in this computer's inbox", cli("now")[1])
        self.assertEqual(cli("set", "--no-inbox")[0], 0)
        self.assertIn("inbox: off", cli("status")[1])
        self.assertEqual(gists(a), ["hello"])
        cli("set", "--inbox", "for-mine")
        cli("now")
        self.assertIn("inbox: on", cli("set", "--inbox")[1])
        self.assertNotIn("for-mine", cli("status")[1])
        self.assertTrue(sy.auto_inbox(sy.load(a._db_path)))
        cli("now")
        self.assertIn("leave for this computer (for-laptop)", cli("status")[1])
        self.assertNotIn("inbox", cli("set", "--two-way")[1])
        self.assertNotIn("inbox", cli("status")[1])


class TestAutomaticInbox(SyncCase):
    """Connect a computer and its inbox works: no topic, name or option."""
    MODE = "push"

    def assistant(self, name="Any Name"):
        cid, _ = self.auth.create_static(name)
        return self.hub.mcp_for(Principal(
            cid, name, frozenset({"memory.read", "memory.write"}), "oauth"))

    def test_a_note_reaches_only_its_computer_with_nothing_set_up(self):
        a, b = self.machine("laptop"), self.machine("Studio PC")
        web = self.assistant()
        web.remember("early", "left before the first sync", topics=["for-laptop"])
        self.sync("laptop")
        self.sync("Studio PC")
        self.assertIn("for-studio-pc -> Studio PC", web.startup_context())
        self.assertIn("delivers this to Studio PC",
                      web.remember("g", "for the PC", topics=["for-studio-pc"]))
        web.remember("n", "for nobody", topics=["laptop"])
        web.remember("both", "for both", topics=["for-laptop", "for-studio-pc"])
        self.assertEqual(self.sync("laptop")["delivered"], 1)
        self.assertEqual(self.sync("Studio PC")["delivered"], 2)
        self.assertEqual(gists(a), ["for both", "left before the first sync"])
        self.assertEqual(gists(b), ["for both", "for the PC"])
        self.assertIn("for-laptop", sy.hosted_hint(a.conn))

    def test_renaming_the_assistant_changes_nothing(self):
        a = self.machine("laptop")
        for n in ("Web One", "Web Two"):
            self.assistant(n).remember(n, f"from {n}", topics=["for-laptop"])
        self.sync("laptop")
        self.assertEqual(gists(a), ["from Web One", "from Web Two"])

    def test_another_computers_memories_stay_out(self):
        a, b = self.machine("laptop"), self.machine("desktop")
        b.store("desktop's own, tagged", topics=["for-laptop"], writer="Any Name")
        self.sync("desktop")
        self.sync("laptop")
        self.assertEqual(gists(a), [])

    def test_a_note_one_computer_sent_back_still_reaches_the_other(self):
        a, b = self.machine("laptop"), self.machine("desktop")
        self.assistant().remember("both", "for both", topics=["for-laptop", "for-desktop"])
        self.sync("laptop")
        a.tag(a.show("both")["id"], "seen")
        self.assertEqual(self.sync("laptop")["sent"], 1)
        self.sync("desktop")
        self.assertEqual(gists(b), ["for both"])

    def test_an_update_replaces_the_note(self):
        a = self.machine("laptop")
        web = self.assistant()
        web.remember("plan", "v1", topics=["for-laptop"])
        self.sync("laptop")
        web.remember("plan", "v2", topics=["for-laptop"])
        self.sync("laptop")
        self.assertEqual(gists(a, live_only=True), ["v2"])

    def test_a_note_is_found_by_its_server_number(self):
        # field note 2026-12-14: a note arrived under a new number, so `show`
        # with the server's number said "no memory" and the reader thought it
        # never came
        a = self.machine("laptop")
        for i in range(5):                       # make the two numberings differ
            a.store(f"local {i}")
        web = self.assistant()
        web.remember("plan", "v1", topics=["for-laptop"])
        with self.server() as s:
            sid = s.conn.execute("SELECT id FROM memory WHERE gist = 'v1'").fetchone()[0]
        rep = self.sync("laptop")
        local = a.show("plan")["id"]
        self.assertNotEqual(local, sid)
        self.assertEqual([(x["server"], x["local"], x["gist"]) for x in rep["arrived"]],
                         [(sid, local, "v1")])
        self.assertEqual(sy.from_server(a.conn, sid), local)
        self.assertEqual(sy.to_server(a.conn, local), sid)
        for ref in (f"server:{sid}", f"s{sid}"):
            self.assertEqual(sy.resolve_server_ref(a.conn, ref)[0], str(local))
        # a later edition arrives and is reported too
        web.remember("plan", "v2", topics=["for-laptop"])
        rep = self.sync("laptop")
        self.assertEqual([x["gist"] for x in rep["arrived"]], ["v2"])
        # a number that is nowhere here points to the server
        self.assertIn("show --hosted 99999", sy.miss_hint(a.conn, "99999"))

    def _cli(self, *argv):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from fornixdb.cli import main
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), \
                mock.patch.object(sy, "spawn_background", return_value=True) as bg:
            rc = main(["--db", self.stores["laptop"]._db_path, "--no-shared", *argv])
        return rc, out.getvalue(), err.getvalue(), bg

    def test_a_miss_here_asks_the_server(self):
        a = self.machine("laptop")
        self.sync("laptop")                       # the server names its inbox
        web = self.assistant()
        web.remember("n", "a note not fetched yet", topics=["for-laptop"])
        web.remember("o", "someone else's", topics=["for-desktop"])
        with self.server() as s:
            mine, other = (s.conn.execute("SELECT id FROM memory WHERE gist = ?", (g,))
                           .fetchone()[0] for g in ("a note not fetched yet",
                                                    "someone else's"))
        for n in range(mine + other + 3):         # this store's own numbers differ
            a.store(f"local {n}")
        a.conn.execute("DELETE FROM memory WHERE id IN (?, ?)", (mine, other))
        a.conn.commit()
        rc, out, err, bg = self._cli("show", str(mine))
        self.assertEqual(rc, 0)
        self.assertIn("a note not fetched yet", out)
        self.assertIn("this is the server's", err)
        self.assertIn("addressed to this computer (for-laptop)", err)
        rc, out, err, bg = self._cli("show", f"s{other}")
        self.assertIn("someone else's", out)
        self.assertNotIn("addressed", err)
        rc, out, err, _ = self._cli("lineage", str(mine))
        self.assertEqual(rc, 0)
        self.assertIn("a note not fetched yet", out)
        # --local never asks; nowhere at all says so
        rc, out, err, _ = self._cli("show", str(mine), "--local")
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("show --hosted", err)
        rc, out, err, _ = self._cli("show", "987654")
        self.assertEqual(rc, 1)
        self.assertIn("not on " + self.url, err)
        # the MCP tool does the same
        from fornixdb.adapters.mcp_server import FornixMCP
        srv = FornixMCP(db_path=a._db_path, shared=False)
        try:
            text = srv.show_memory(str(mine))
        finally:
            srv.store.close()
        self.assertIn("this is the server's", text)
        self.assertIn("addressed to this computer", text)

    def test_an_offline_server_leaves_the_hint(self):
        a = self.machine("laptop")
        self.sync("laptop")
        self.srv.shutdown()
        self.srv.server_close()
        self.srv = mock.Mock()                    # tearDown closes it again
        rc, out, err, _ = self._cli("show", "4242")
        self.assertEqual(rc, 1)
        self.assertIn("show --hosted 4242", err)
        self.assertIn("didn't answer", err)

    def test_a_plain_number_that_clashes_says_which_is_which(self):
        a = self.machine("laptop")
        self.assistant().remember("n", "the note", topics=["for-laptop"])
        with self.server() as s:
            sid = s.conn.execute("SELECT id FROM memory WHERE gist = 'the note'"
                                 ).fetchone()[0]
        while a.conn.execute("SELECT COALESCE(MAX(id), 0) FROM memory").fetchone()[0] < sid:
            a.store("filler")                    # this store has its own #sid
        self.sync("laptop")
        ref, note = sy.resolve_server_ref(a.conn, str(sid))
        self.assertEqual(ref, str(sid))          # the plain number stays local
        self.assertIn(f"show server:{sid}", note)

    def test_a_store_that_does_not_sync_gets_no_hint(self):
        st = MemoryStore(db_path=str(self.d / "lonely.db"))
        try:
            self.assertIsNone(sy.miss_hint(st.conn, "12"))
            self.assertEqual(sy.resolve_server_ref(st.conn, "12"), ("12", None))
        finally:
            st.close()

    def test_the_computer_checks_what_the_server_sends(self):
        a = self.machine("laptop")
        self.assistant().remember("w", "wanted", topics=["for-laptop"])
        from fornixdb.merge import store_uuid
        with self.server() as s:
            s.store("synced up by another", topics=["for-laptop"])
            page = self.d / "page.db"
            sy.build_delta(s.conn, [1, 2], page)
            uid = store_uuid(s.conn)
        # a server that doesn't say who wrote what: nothing is taken
        sy.apply_corrections(a.conn, page, uid, label="server", inbox=sy.clean_inbox(
            {"topics": ["for-laptop"], "direct": True}))
        self.assertEqual(gists(a), [])
        page.unlink()
        with self.server() as s:
            sy.build_delta(s.conn, [1, 2], page)
        vouch(page, 1)
        sy.apply_corrections(a.conn, page, uid, label="server", inbox=sy.clean_inbox(
            {"topics": ["for-laptop"], "direct": True}))
        self.assertEqual(gists(a), ["wanted"])

    def test_off_stays_off(self):
        a = self.machine("laptop")
        self.assistant().remember("n", "hello", topics=["for-laptop"])
        sy.save(a._db_path, self.url, sy.load(a._db_path)["token"], inbox={})
        sy.set_mode(a._db_path, a.conn, "both")
        sy.set_mode(a._db_path, a.conn, "push")
        self.assertFalse(sy.auto_inbox(sy.load(a._db_path)))
        self.sync("laptop")
        self.assertEqual(gists(a), [])
        self.assertEqual(self.auth.inboxes(), [])

    def test_a_1_14_server_then_an_upgrade_loses_no_note(self):
        a = self.machine("laptop")
        self.assistant().remember("n", "hello", topics=["for-laptop"])
        real, sy.auto_topic = sy.auto_topic, lambda name: None
        try:
            self.assertFalse(self.sync("laptop")["old_inbox"])
        finally:
            sy.auto_topic = real
        self.assertEqual(gists(a), [])
        self.sync("laptop")
        self.assertEqual(gists(a), ["hello"])

    def test_the_topic_comes_from_the_name(self):
        for name, want in (("studio-pc", "for-studio-pc"), ("My Laptop_2", "for-my-laptop-2"),
                           ("Élan", "for-élan"), ("!!!", None), (None, None)):
            self.assertEqual(sy.auto_topic(name), want)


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


class TestUnlinkAcross(SyncCase):
    """A link taken back stays gone, whichever computer syncs next."""

    def setUp(self):
        super().setUp()
        self.a, self.b = self.machine("laptop"), self.machine("desktop")
        self.x, self.y = self.a.store("the shed plan"), self.a.store("a recipe")

    def links(self, s):
        return [tuple(r) for r in s.conn.execute(
            "SELECT a.gist, b.gist, l.relation FROM memory_link l JOIN memory a ON "
            "a.id = l.memory_id JOIN memory b ON b.id = l.related_id ORDER BY 1, 2, 3")]

    def everywhere(self, *stores):
        with self.server() as s:
            return [self.links(x) for x in (s, *stores)]

    def id(self, s, gist):
        return s.conn.execute("SELECT id FROM memory WHERE gist = ? AND "
                              "superseded_time IS NULL", (gist,)).fetchone()[0]

    def round(self, *names):
        for n in names:
            self.sync(n)

    def push_only(self, name="desktop"):
        s = self.stores[name]
        sy.save(s._db_path, self.url, sy.load(s._db_path)["token"], mode="push")

    LINK = ("the shed plan", "a recipe", "relates")

    def test_a_late_copy_does_not_bring_it_back(self):
        self.a.link(self.x, self.y)
        self.round("laptop", "desktop")
        self.assertEqual(self.links(self.b), [self.LINK])
        self.a.unlink(self.x, self.y)
        self.sync("laptop")
        self.b.tag(self.id(self.b, "a recipe"), "kitchen")     # sent before it has heard
        self.round("desktop", "laptop", "desktop")
        self.assertEqual(self.everywhere(self.a, self.b), [[], [], []])

    def test_made_again_on_purpose_it_stays(self):
        self.a.link(self.x, self.y)
        self.round("laptop", "desktop")
        self.a.unlink(self.x, self.y)
        self.round("laptop", "desktop")
        self.b.link(self.id(self.b, "the shed plan"), self.id(self.b, "a recipe"))
        self.round("desktop", "laptop")
        self.assertEqual(self.everywhere(self.a, self.b), [[self.LINK]] * 3)
        self.a.unlink(self.x, self.y)                          # and away again
        self.round("laptop", "desktop")
        self.assertEqual(self.everywhere(self.a, self.b), [[], [], []])

    def test_a_computer_that_only_sends_hears_of_it(self):
        self.push_only("laptop")
        self.a.link(self.x, self.y)
        self.round("laptop", "desktop")
        self.b.store("only on the desktop")
        self.b.unlink(self.id(self.b, "the shed plan"), self.id(self.b, "a recipe"))
        self.round("desktop", "laptop")
        self.assertEqual(self.everywhere(self.a, self.b), [[], [], []])
        self.assertNotIn("only on the desktop", gists(self.a))
        self.a.tag(self.x, "garden")
        self.round("laptop", "desktop")
        self.assertEqual(self.everywhere(self.a, self.b), [[], [], []])

    def test_a_removal_beside_a_foreign_memory_sends_nothing_of_it(self):
        self.push_only("laptop")
        self.sync("laptop")
        with self.server() as s:
            z = s.store("somebody else's secret")
            x = self.id(s, "the shed plan")
            s.link(x, z)
            s.unlink(x, z)
        self.sync("laptop")
        self.assertEqual(gists(self.a), ["a recipe", "the shed plan"])

    def test_a_link_made_during_the_sync_is_kept(self):
        self.push_only("laptop")
        self.a.link(self.x, self.y)
        self.sync("laptop")
        self.a.unlink(self.x, self.y)
        page = self.hub.sync_page

        def meanwhile(*a, **k):
            self.a.link(self.x, self.y)
            return page(*a, **k)
        self.hub.sync_page = meanwhile
        self.sync("laptop")
        self.hub.sync_page = page
        self.assertEqual(self.links(self.a), [self.LINK])
        self.sync("laptop")
        self.assertEqual(self.everywhere(self.a), [[self.LINK]] * 2)

    def test_before_the_first_sync_after_an_upgrade(self):
        self.a.link(self.x, self.y)
        self.sync("laptop")
        self.a.conn.execute("DROP TRIGGER sync_j_unlink")
        self.a.unlink(self.x, self.y)
        self.round("laptop", "laptop")
        self.assertEqual(self.everywhere(self.a), [[], []])

    def test_an_older_server_gets_it_once_it_is_upgraded(self):
        for mode in ("both", "push"):
            with self.subTest(mode):
                sy.save(self.a._db_path, self.url, sy.load(self.a._db_path)["token"], mode=mode)
                self.a.link(self.x, self.y)
                info = self.hub.sync_info
                self.hub.sync_info = lambda *a: {**info(*a), "features": [
                    f for f in info(*a)["features"] if f != "unlinks"]}
                self.sync("laptop")
                self.a.unlink(self.x, self.y)
                self.a.tag(self.x, "garden-" + mode)
                self.assertEqual(self.sync("laptop")["held_unlinks"], 1)
                rep = self.sync("laptop")
                self.assertEqual((rep["held_unlinks"], rep["sent"]), (1, 0))
                self.assertEqual(self.everywhere(self.a), [[self.LINK], []])
                self.hub.sync_info = info
                self.assertEqual(self.sync("laptop")["held_unlinks"], 0)
                self.assertEqual(self.everywhere(self.a), [[], []])

    def test_a_computer_upgraded_later_catches_up(self):
        for mode in ("both", "push"):
            with self.subTest(mode):
                sy.save(self.a._db_path, self.url, sy.load(self.a._db_path)["token"], mode=mode)
                self.a.link(self.x, self.y)
                self.round("laptop", "desktop")
                self.b.unlink(self.id(self.b, "the shed plan"), self.id(self.b, "a recipe"))
                self.round("desktop", "laptop")
                with self.a.conn as c:             # the older version let it pass
                    c.execute("INSERT INTO memory_link VALUES (?, ?, 'relates')",
                              (self.x, self.y))
                    c.execute("DELETE FROM sync_journal")
                    c.execute("DELETE FROM meta WHERE key = 'sync_unlinks'")
                self.sync("laptop")
                self.assertEqual(self.everywhere(self.a, self.b), [[], [], []])

    def test_the_record_of_a_replacement_stays(self):
        old, new = self.a.store("gate code 1111"), self.a.store("gate code 2222")
        self.a.link(new, old, "supersedes")
        self.round("laptop", "desktop")
        rec = [("gate code 2222", "gate code 1111", "supersedes")]
        for first in ("desktop", "laptop"):
            with self.subTest(first):
                if first == "desktop":             # the server knows of it first
                    self.b.supersede(self.id(self.b, "gate code 1111"),
                                     self.id(self.b, "gate code 2222"))
                    self.sync("desktop")
                    self.a.unlink(new, old)
                    self.round("laptop", "desktop", "laptop")
                    self.assertEqual(self.everywhere(self.a, self.b), [rec] * 3)
                else:                              # the server hears of the removal first
                    o, n = self.a.store("code 3"), self.a.store("code 4")
                    self.a.link(n, o, "supersedes")
                    self.round("laptop", "desktop")
                    self.b.supersede(self.id(self.b, "code 3"), self.id(self.b, "code 4"))
                    self.a.unlink(n, o)
                    self.round("laptop", "desktop", "laptop")
                    both = sorted(rec + [("code 4", "code 3", "supersedes")])
                    self.assertEqual(self.everywhere(self.a, self.b), [both] * 3)

    def test_made_on_two_computers_and_removed_on_one(self):
        self.round("laptop", "desktop")
        self.a.link(self.x, self.y)
        self.b.link(self.id(self.b, "the shed plan"), self.id(self.b, "a recipe"))
        self.sync("laptop")
        self.a.unlink(self.x, self.y)
        self.round("laptop", "desktop", "laptop")
        self.assertEqual(self.everywhere(self.a, self.b), [[], [], []])
        self.b.link(self.id(self.b, "the shed plan"), self.id(self.b, "a recipe"))
        self.round("desktop", "laptop")            # knowing of the removal, it counts
        self.assertEqual(self.everywhere(self.a, self.b), [[self.LINK]] * 3)

    def test_made_again_after_a_fetch_that_failed(self):
        for only_sends in (False, True):
            with self.subTest(only_sends=only_sends):
                if only_sends:
                    self.push_only("laptop")
                self.a.link(self.x, self.y)
                self.round("laptop", "desktop")
                self.a.unlink(self.x, self.y)
                with mock.patch.object(self.hub, "sync_page", None), self.assertRaises(sy.SyncError):
                    self.sync("laptop")
                self.assertEqual(self.everywhere(), [[]])      # the removal did arrive
                self.a.link(self.x, self.y)
                self.round("laptop", "desktop", "laptop")
                self.assertEqual(self.everywhere(self.a, self.b), [[self.LINK]] * 3)
                self.assertIsNone(sy._meta(self.a.conn, "sync_sent_unlinks"))

    def test_made_again_after_the_backup_a_server_went_back_to(self):
        self.a.link(self.x, self.y)
        self.round("laptop", "desktop")
        self.a.unlink(self.x, self.y)
        self.round("laptop", "desktop")

        def copy(src, dest):
            a, b = sqlite3.connect(src), sqlite3.connect(dest)
            a.backup(b)
            a.close()
            b.close()
        copy(self.server_db, self.d / "copy.db")
        self.b.link(self.id(self.b, "the shed plan"), self.id(self.b, "a recipe"))
        self.round("desktop", "laptop")
        copy(self.d / "copy.db", self.server_db)
        self.assertTrue(self.sync("laptop")["server_restored"])
        self.round("desktop", "laptop")
        self.assertEqual(self.everywhere(self.a, self.b), [[self.LINK]] * 3)

    def test_removed_after_a_server_went_back_is_not_undone_by_a_late_computer(self):
        """The other computer read the old journal further than the restored one
        goes: that says nothing about a removal written after the restore."""
        self.a.link(self.x, self.y)
        self.round("laptop", "desktop")

        def copy(src, dest):
            a, b = sqlite3.connect(src), sqlite3.connect(dest)
            a.backup(b)
            a.close()
            b.close()
        copy(self.server_db, self.d / "copy.db")
        for i in range(6):                      # the journal both read grows on
            self.a.tag(self.x, f"churn-{i}")
            self.round("laptop", "desktop")
            self.a.untag(self.x, f"churn-{i}")
            self.round("laptop", "desktop")
        copy(self.d / "copy.db", self.server_db)
        self.assertTrue(self.sync("laptop")["server_restored"])
        self.a.unlink(self.x, self.y)
        self.sync("laptop")
        self.assertTrue(self.sync("desktop")["server_restored"])
        self.round("laptop", "desktop")
        self.assertEqual(self.everywhere(self.a, self.b), [[]] * 3)

    def test_made_again_after_an_upload_answer_that_was_lost(self):
        """The server took the removal in; the answer never arrived."""
        self.a.link(self.x, self.y)
        self.round("laptop", "desktop")
        self.a.unlink(self.x, self.y)
        real = sy._upload

        def lost(*a, **k):
            real(*a, **k)
            raise sy.SyncError("connection dropped")
        with mock.patch.object(sy, "_upload", lost), self.assertRaises(sy.SyncError):
            self.sync("laptop")
        self.a.link(self.x, self.y)
        self.round("laptop", "desktop", "laptop")
        self.assertEqual(self.everywhere(self.a, self.b), [[self.LINK]] * 3)

    def lost_answer(self):
        real = sy._upload

        def lost(*a, **k):
            real(*a, **k)
            raise sy.SyncError("connection dropped")
        with mock.patch.object(sy, "_upload", lost), self.assertRaises(sy.SyncError):
            self.sync("laptop")

    def test_a_removal_sent_again_leaves_a_link_made_again_elsewhere(self):
        """The server took the removal in, the answer was lost; another computer
        heard of it and made the link again on purpose. The same old removal,
        sent a second time, is not about that new link."""
        for only_sends in (False, True):
            with self.subTest(only_sends=only_sends):
                if only_sends:
                    self.push_only("laptop")
                self.a.link(self.x, self.y)
                self.round("laptop", "desktop")
                self.a.unlink(self.x, self.y)
                self.lost_answer()
                self.assertEqual(self.everywhere(), [[]])
                self.sync("desktop")
                self.b.link(self.id(self.b, "the shed plan"), self.id(self.b, "a recipe"))
                self.sync("desktop")
                self.sync("laptop")                 # the removal goes out again
                self.assertEqual(self.everywhere(self.b), [[self.LINK]] * 2)
                self.b.unlink(self.id(self.b, "the shed plan"), self.id(self.b, "a recipe"))
                self.round("desktop", "laptop", "desktop")

    def test_a_removal_of_a_link_whose_own_upload_went_unanswered_still_counts(self):
        """This computer made the link, the answer to that upload was lost, and
        it took the link back before its next sync: the server's entry for the
        link is its own, not news it has yet to hear."""
        self.round("laptop", "desktop")
        self.a.link(self.x, self.y)
        self.lost_answer()
        self.assertEqual(self.everywhere(), [[self.LINK]])
        self.a.unlink(self.x, self.y)
        self.round("laptop", "desktop", "laptop")
        self.assertEqual(self.everywhere(self.a, self.b), [[]] * 3)

    def test_removed_again_after_own_remake_between_two_lost_answers(self):
        """Removed, answer lost; made again here, answer lost; removed again.
        The server's entry for the link is this computer's own second make."""
        self.a.link(self.x, self.y)
        self.round("laptop", "desktop")
        self.a.unlink(self.x, self.y)
        self.lost_answer()
        self.a.link(self.x, self.y)
        self.lost_answer()
        self.assertEqual(self.everywhere(), [[self.LINK]])
        self.a.unlink(self.x, self.y)
        self.round("laptop", "desktop", "laptop")
        self.assertEqual(self.everywhere(self.a, self.b), [[]] * 3)

    def test_removed_made_and_removed_again_between_failed_fetches(self):
        """A second removal of the same link is a new one, counted from its own
        first upload."""
        self.a.link(self.x, self.y)
        self.round("laptop", "desktop")

        def fetch_fails():
            with mock.patch.object(self.hub, "sync_page", None), \
                    self.assertRaises(sy.SyncError):
                self.sync("laptop")
        self.a.unlink(self.x, self.y)
        fetch_fails()
        self.a.link(self.x, self.y)
        fetch_fails()
        self.assertEqual(self.everywhere(), [[self.LINK]])
        self.a.unlink(self.x, self.y)
        self.round("laptop", "desktop", "laptop")
        self.assertEqual(self.everywhere(self.a, self.b), [[]] * 3)

    def test_a_second_failed_fetch_does_not_cover_a_removal_never_heard_of(self):
        """Each removal sent counts up to its own upload, not to a later one."""
        back = (self.y, self.x)
        self.a.link(self.x, self.y)
        self.a.link(*back)
        self.round("laptop", "desktop")

        def fetch_fails():
            with mock.patch.object(self.hub, "sync_page", None), \
                    self.assertRaises(sy.SyncError):
                self.sync("laptop")
        self.a.unlink(self.x, self.y)
        fetch_fails()
        self.sync("desktop")
        x, y = (self.id(self.b, g) for g in ("the shed plan", "a recipe"))
        self.b.link(x, y)
        self.sync("desktop")
        self.b.unlink(x, y)             # the laptop never hears of this one
        self.sync("desktop")
        self.a.unlink(*back)
        fetch_fails()
        self.a.link(self.x, self.y)
        self.round("laptop", "desktop", "laptop")
        self.assertEqual(self.everywhere(self.a, self.b), [[]] * 3)

    def test_sent_removals_recorded_by_the_version_before_are_still_read(self):
        sy._set_meta(self.a.conn, sync_sent_unlinks='{"top": 7, "links": [[1, 2, "relates"]]}')
        self.assertEqual(sy._sent_unlinks(self.a.conn), {(1, 2, "relates"): 7})
        self.assertEqual(sy._knows_own(self.a.conn, {(1, 2, "relates")}, 3), 7)
        self.assertEqual(sy._knows_own(self.a.conn, {(2, 1, "relates")}, 3), 3)

    def made_again_only_on_the_desktop_then_the_server_goes_back(self):
        self.a.link(self.x, self.y)
        self.round("laptop", "desktop")
        self.a.unlink(self.x, self.y)
        self.round("laptop", "desktop")

        def copy(src, dest):
            a, b = sqlite3.connect(src), sqlite3.connect(dest)
            a.backup(b)
            a.close()
            b.close()
        copy(self.server_db, self.d / "copy.db")
        self.b.link(self.id(self.b, "the shed plan"), self.id(self.b, "a recipe"))
        self.sync("desktop")
        copy(self.d / "copy.db", self.server_db)

    def test_made_again_after_the_backup_when_a_question_to_the_server_fails(self):
        self.made_again_only_on_the_desktop_then_the_server_goes_back()
        real, asked = sy._SyncClient.get, []

        def get(cli, path, body=None, **k):
            if path == "/sync/info":
                asked.append(path)
                if len(asked) == 2:
                    raise sy.SyncError("timed out")
            return real(cli, path, body, **k)
        with mock.patch.object(sy._SyncClient, "get", get), \
                self.assertRaises(sy.SyncError):
            self.sync("desktop")
        self.round("desktop", "laptop", "desktop")
        self.assertEqual(self.everywhere(self.a, self.b), [[self.LINK]] * 3)

    def test_made_again_after_the_backup_when_the_upload_fails_once(self):
        self.made_again_only_on_the_desktop_then_the_server_goes_back()
        with mock.patch.object(sy, "_upload", side_effect=sy.SyncError("dropped")), \
                self.assertRaises(sy.SyncError):
            self.sync("desktop")
        self.round("desktop", "laptop", "desktop")
        self.assertEqual(self.everywhere(self.a, self.b), [[self.LINK]] * 3)
        self.assertIsNone(sy._meta(self.b.conn, "sync_restored_read"))

    def test_made_again_beside_a_journal_from_before_this_version(self):
        for when in ("linked after the upgrade", "linked before it"):
            with self.subTest(when):
                self.a.link(self.x, self.y)
                self.round("laptop", "desktop")
                self.a.unlink(self.x, self.y)
                self.round("laptop", "desktop")
                x, y = (self.id(self.b, g) for g in ("the shed plan", "a recipe"))
                self.b.conn.executescript(
                    "DROP TRIGGER sync_j_link; CREATE TRIGGER sync_j_link AFTER INSERT ON "
                    "memory_link BEGIN INSERT INTO sync_journal(memory_id, what) "
                    "VALUES (new.memory_id, 'link'); END;")
                if when == "linked before it":
                    with self.b.conn as c:
                        c.execute("INSERT INTO memory_link VALUES (?, ?, 'relates')", (x, y))
                else:
                    self.b.link(x, y)
                self.round("desktop", "laptop")
                self.assertEqual(self.everywhere(self.a, self.b), [[self.LINK]] * 3)

    def test_a_number_used_again_is_another_memory(self):
        self.a.link(self.x, self.y)
        self.sync("laptop")
        self.a.unlink(self.x, self.y)
        self.sync("laptop")
        with self.server() as s:
            sid = self.id(s, "a recipe")
            with s.conn as c:                      # pruned, and its number given out again
                c.execute("DELETE FROM memory WHERE id = ?", (sid,))
            self.assertEqual(s.store("a new recipe"), sid)
            x = self.id(s, "the shed plan")
            self.assertNotIn((x, sid, "relates"), sy.removed_links(s.conn))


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
        # a new shared tier says once which cap it took; not part of this output
        MemoryStore(db_path=os.environ["FORNIXDB_SHARED_DB"]).close()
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
