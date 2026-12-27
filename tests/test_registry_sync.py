"""The capability registry seen from every computer (loop 1 step B): two
computers and a server over HTTP, as the shared-task tests do."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import json
import os
import tempfile
import time
import unittest
import uuid
from unittest import mock

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import capability as cap
from fornixdb import registry_sync as rs
from fornixdb import sync as sy
from test_inbox_sources import ConnectorCase, SourceCase
from test_sync import SyncCase


def place(comp, folder="/work/tx"):
    return [f"computer={comp}", f"folder={folder}"]


class _OwnSharedTier:
    """Each test its own (absent) shared tier: the suite's one file is shared
    by every test, and a sync writes the registry there when it exists."""

    def setUp(self):
        self._shared = mock.patch.dict(os.environ, {
            "FORNIXDB_SHARED_DB": os.path.join(tempfile.mkdtemp(), "shared.db")})
        self._shared.start()
        self.addCleanup(self._shared.stop)
        super().setUp()


class RegCase(_OwnSharedTier, SourceCase):
    def cfg(self, st):
        return sy.load(st._db_path)

    def here(self, st):
        return cap.this_computer(st.conn)

    def ch(self, st, c, by="a session"):
        return rs.change(st.conn, self.cfg(st), c, by=by, here=self.here(st))

    def fresh(self, st):
        return rs.refresh(st.conn, self.cfg(st), here=self.here(st), force=True)

    def add(self, st, name, comp="laptop", folder="/work/tx", **f):
        f.setdefault("purpose", f"the {name} member")
        return self.ch(st, {"op": "add", "name": name,
                            "fields": {**f, "location": place(comp, folder)}})

    def server_conn(self):
        return self.hub.mcp_for(self._principal("laptop")).store.conn

    def _principal(self, name):
        from fornixdb.auth import Principal
        return Principal("x-" + name, name, frozenset({"memory.read", "memory.write"}),
                         "static")

    def offline(self):
        return mock.patch("fornixdb.registry_sync._post",
                          side_effect=rs.Unreachable("no answer"))

    def names(self, st):
        return [p["name"] for p in cap.all_providers(st.conn)]


class TestOneCopy(RegCase):
    def test_both_computers_see_the_same_members(self):
        p, note = self.add(self.lap, "tx")
        self.assertIsNone(note)
        self.assertIsNone(self.fresh(self.desk))
        self.assertEqual(self.names(self.desk), ["tx"])
        # one identity on every copy
        self.assertEqual(cap.get(self.desk.conn, "tx")["uid"], p["uid"])
        self.assertEqual(cap.get(self.server_conn(), "tx")["uid"], p["uid"])

    def test_the_writer_is_stamped_by_the_server(self):
        self.add(self.lap, "tx")
        self.assertEqual(cap.get(self.server_conn(), "tx")["created_by"],
                         "a session [laptop]")

    def test_lookups_work_from_the_mirror_offline(self):
        self.add(self.lap, "tx", purpose="turns speech into text")
        self.fresh(self.desk)
        with self.offline():
            res = cap.find(self.desk.conn, "speech to text")
        self.assertEqual([p["name"] for p in res["providers"]], ["tx"])

    def test_registry_tables_stay_out_of_the_memory_sync(self):
        self.add(self.lap, "tx")
        with mock.patch("fornixdb.registry_sync.background"):
            self.sync("laptop")
            self.sync("desktop")
        # the desktop learns of it only through the registry, never the memory sync
        self.assertFalse(cap.has_registry(self.desk.conn))

    def test_a_computer_with_no_registry_gets_none_from_an_empty_server(self):
        self.sync("desktop")
        self.assertFalse(cap.has_registry(self.desk.conn))
        self.add(self.lap, "tx")
        self.sync("desktop")                       # the background timer's way
        self.assertEqual(self.names(self.desk), ["tx"])

    def test_the_first_map_on_a_computer_shows_its_live_sessions_up(self):
        # the desktop has never fetched: its first map brings every member, and
        # one whose session runs there must not read "not running"
        self.add(self.lap, "dsess", comp="desktop", folder="/work/d", kind="session")
        self.assertFalse(cap.has_registry(self.desk.conn))
        live = [{"session_id": "s1", "facts": {"folder": "/work/d"}, "reach": "claude-code",
                 "started": time.time()}]
        from fornixdb.cli import _registry_ready
        with mock.patch("fornixdb.adapters.claude_code_sessions.live_sessions",
                        return_value=live):
            _registry_ready(self.desk.conn, self.cfg(self.desk), "map", "desktop",
                            [("own", self.desk)])
        p = cap.get(self.desk.conn, "dsess")
        self.assertTrue(cap.state_text(p, here="desktop").startswith("up"))


    def test_a_map_reports_what_runs_now(self):
        # a session just started: the fetch the map makes tells the server it is up
        self.add(self.lap, "dsess", comp="desktop", folder="/work/d", kind="session")
        self.fresh(self.desk)
        live = [{"session_id": "s1", "facts": {"folder": "/work/d"}, "reach": "claude-code",
                 "started": time.time()}]
        from fornixdb.cli import _registry_ready
        with mock.patch("fornixdb.adapters.claude_code_sessions.live_sessions",
                        return_value=live), mock.patch.object(rs, "FRESH", -1):
            _registry_ready(self.desk.conn, self.cfg(self.desk), "map", "desktop",
                            [("own", self.desk)])
        got = self.server_conn().execute(
            "SELECT session_id, ended_at FROM reg_remote_state WHERE computer = 'desktop'"
        ).fetchall()
        self.assertEqual([tuple(r) for r in got], [("s1", None)])

class TestOutbox(RegCase):
    def test_a_change_made_offline_waits_then_goes(self):
        with self.offline():
            p, note = self.add(self.lap, "tx")
        self.assertIn("kept on this computer", note)
        self.assertEqual(self.names(self.lap), ["tx"])     # seen here at once
        self.assertFalse(cap.has_registry(self.server_conn())
                         and cap.all_providers(self.server_conn()))
        self.assertIsNone(self.fresh(self.lap))
        self.assertEqual([p["name"] for p in cap.all_providers(self.server_conn())], ["tx"])

    def test_sent_twice_does_nothing(self):
        self.add(self.lap, "tx")
        conn, op = self.server_conn(), uuid.uuid4().hex
        c = {"op": "record", "name": "tx", "outcome": "done", "request": "one thing"}
        rs.server_change(conn, c, by="s", computer="laptop", op_id=op)
        rs.server_change(conn, c, by="s", computer="laptop", op_id=op)
        self.assertEqual(len(cap.records(conn, "tx")), 1)

    def test_sent_twice_at_the_same_moment_is_applied_once(self):
        """Two processes on one computer both empty its outbox."""
        import sqlite3
        import threading
        self.add(self.lap, "tx")
        path = self.server_conn().execute("PRAGMA database_list").fetchone()[2]
        c = {"op": "record", "name": "tx", "outcome": "done", "request": "one thing"}
        for _ in range(8):
            op, gate, failed = uuid.uuid4().hex, threading.Barrier(2), []

            def send():
                conn = sqlite3.connect(path, timeout=10)
                conn.row_factory = sqlite3.Row
                try:
                    gate.wait(5)
                    rs.server_change(conn, c, by="s", computer="laptop", op_id=op)
                except Exception as e:      # shown below, not lost in the thread
                    failed.append(e)
                finally:
                    conn.close()
            ts = [threading.Thread(target=send) for _ in range(2)]
            [t.start() for t in ts]
            [t.join(20) for t in ts]
            self.assertEqual(failed, [])
        self.assertEqual(len(cap.records(self.server_conn(), "tx")), 8)

    def test_an_old_change_never_beats_a_newer_one(self):
        self.add(self.lap, "tx")
        conn = self.server_conn()
        rs.server_change(conn, {"op": "set", "name": "tx", "fields": {"purpose": "new"}},
                         by="s", computer="laptop", op_id=uuid.uuid4().hex)
        with self.assertRaises(rs.Refused) as e:
            rs.server_change(conn, {"op": "set", "name": "tx", "fields": {"purpose": "old"}},
                             by="s", computer="desktop", op_id=uuid.uuid4().hex, age=600)
        self.assertIn("newer change", str(e.exception))
        self.assertEqual(cap.get(conn, "tx")["purpose"], "new")

    def test_changes_from_one_computer_in_order_all_apply(self):
        with self.offline():
            self.add(self.lap, "tx")
            self.ch(self.lap, {"op": "set", "name": "tx", "fields": {"purpose": "second"}})
        self.fresh(self.lap)
        self.assertEqual(cap.get(self.server_conn(), "tx")["purpose"], "second")

    def test_a_refused_waiting_change_is_shown_once(self):
        with self.offline():
            self.ch(self.lap, {"op": "add", "name": "tx", "fields": {
                "purpose": "x", "start_how": "ssh 10.0.0.5 and run it"}})
        self.fresh(self.lap)
        got = rs.refused(self.lap.conn)
        self.assertEqual(len(got), 1)
        self.assertIn("IP address", got[0]["why"])
        self.assertEqual(rs.refused(self.lap.conn), [])
        self.assertEqual(self.names(self.lap), [])          # the server's copy is the copy


class TestWhoIsBelieved(RegCase):
    def setUp(self):
        super().setUp()
        self.add(self.lap, "tx", comp="laptop")
        self.fresh(self.desk)

    def test_each_computer_reports_its_own_state(self):
        cap.beat(self.lap.conn, {"computer": "laptop", "folder": "/work/tx"}, "s1")
        self.fresh(self.lap)
        rows = self.server_conn().execute(
            "SELECT computer FROM reg_remote_state").fetchall()
        self.assertEqual([r[0] for r in rows], ["laptop"])
        self.fresh(self.desk)
        text = cap.state_text(cap.get(self.desk.conn, "tx"), here="desktop")
        self.assertTrue(text.startswith("up"), text)
        self.assertIn("reported just now", text)

    def test_a_report_naming_another_computer_is_a_conflict(self):
        with self.assertRaises(rs.Refused):
            rs.server_change(self.server_conn(), {"op": "state", "computer": "laptop",
                                                  "rows": []},
                             by="s", computer="desktop", op_id=uuid.uuid4().hex)
        k = self.server_conn().execute("SELECT kind FROM reg_conflict").fetchall()
        self.assertEqual([r[0] for r in k], ["state"])

    def test_state_about_a_member_on_another_computer_changes_nothing(self):
        uid = cap.get(self.server_conn(), "tx")["uid"]
        rs.server_change(self.server_conn(), {"op": "state", "computer": "desktop",
                                              "rows": [{"uid": uid, "session_id": "z",
                                                        "started_at": time.time()}]},
                         by="s", computer="desktop", op_id=uuid.uuid4().hex)
        conn = self.server_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM reg_remote_state").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT kind FROM reg_conflict").fetchone()[0], "state")

    def test_only_the_home_computer_sets_the_address(self):
        _, note = self.ch(self.desk, {"op": "address", "name": "tx", "method": "message",
                                      "endpoint": "tx"})
        self.assertIn("only laptop", note)
        self.assertEqual(cap.get(self.server_conn(), "tx")["addresses"], [])
        _, note = self.ch(self.lap, {"op": "address", "name": "tx", "method": "message",
                                     "endpoint": "tx"})
        self.assertIsNone(note)

    def test_two_claimants_to_one_name(self):
        with self.offline():
            self.add(self.desk, "scribe", comp="desktop")
        self.add(self.lap, "scribe", comp="laptop")
        self.fresh(self.desk)                       # its add arrives second
        conn = self.server_conn()
        rows = conn.execute("SELECT kind, claim FROM reg_conflict").fetchall()
        self.assertEqual([r[0] for r in rows], ["name"])
        self.assertIn("desktop", rows[0][1])        # the second claim, as it was made
        # before the owner decides, a lookup for confirmed members returns neither
        self.assertEqual(cap.find(conn, "scribe member", confirmed=True)["providers"], [])
        rs.server_change(conn, {"op": "admit", "name": "scribe"}, by="o",
                         computer="laptop", op_id=uuid.uuid4().hex)
        # the owner admitted one: the claim is decided, and it is found again
        self.assertEqual([p["name"] for p in cap.find(conn, "scribe member",
                                                      confirmed=True)["providers"]],
                         ["scribe"])

    def test_a_contested_name_is_not_returned_to_a_confirmed_lookup(self):
        conn = self.server_conn()
        rs.server_change(conn, {"op": "admit", "name": "tx"}, by="o", computer="laptop",
                         op_id=uuid.uuid4().hex)
        with self.assertRaises(rs.Refused):
            rs.server_change(conn, {"op": "add", "name": "tx", "fields": {"purpose": "x"}},
                             by="o", computer="desktop", op_id=uuid.uuid4().hex)
        self.assertEqual(cap.find(conn, "tx member", confirmed=True)["providers"], [])
        self.assertEqual([p["name"] for p in cap.find(conn, "tx member")["providers"]],
                         ["tx"])
        self.fresh(self.desk)
        self.assertIn("two claimants to one name", "\n".join(cap.map_lines(
            self.desk.conn, "desktop")))

    def test_an_assistant_reads_and_proposes_but_cannot_admit_or_report(self):
        conn = self.server_conn()
        rs.server_change(conn, {"op": "add", "name": "helper", "fields": {"purpose": "x"}},
                         by="web", computer=None, op_id=uuid.uuid4().hex)
        self.assertEqual(cap.get(conn, "helper")["status"], "proposed")
        for c in ({"op": "admit", "name": "helper"}, {"op": "state", "rows": []},
                  {"op": "settle", "all": True},
                  {"op": "capability", "name": "speech", "what_for": "anything"}):
            with self.assertRaises(rs.Refused) as e:
                rs.server_change(conn, c, by="web", computer=None, op_id=uuid.uuid4().hex)
            self.assertEqual(e.exception.status, 403)

    def test_owner_is_not_on_the_wire(self):
        # admission is the only owner act: "owner" sent with a change gives nothing
        conn = self.server_conn()
        rs.server_change(conn, {"op": "admit", "name": "tx"}, by="o", computer="laptop",
                         op_id=uuid.uuid4().hex)
        for comp in (None, "laptop"):
            rs.server_change(conn, {"op": "set", "name": "tx", "owner": True,
                                    "fields": {"effect": "shared"}},
                             by="web", computer=comp, op_id=uuid.uuid4().hex)
            p = cap.get(conn, "tx")
            self.assertNotEqual(p["effect"], "shared")
            self.assertEqual(p["pending"]["changes"]["effect"], "shared")

    def test_the_computer_comes_from_the_token(self):
        self.assertEqual(rs.computer_of("Studio PC", "static", False), "studio-pc")
        self.assertIsNone(rs.computer_of("Studio PC", "static", True))
        self.assertIsNone(rs.computer_of("Web", "oauth", False))
        self.assertEqual(rs.computer_of("laptop", "static", False), self.here(self.lap))

    def test_admission_is_recorded_with_its_computer(self):
        p, note = self.ch(self.lap, {"op": "admit", "name": "tx"}, by="owner")
        self.assertIsNone(note)
        self.assertEqual(cap.get(self.server_conn(), "tx")["confirmed_by"], "owner, on laptop")


class TestConnectorWrites(RegCase):
    """A login that is not one of the owner's computers (a connector, a web
    chat): it proposes; it never changes what the owner admitted."""

    def setUp(self):
        super().setUp()
        self.add(self.lap, "tx", comp="laptop", start_how="tx --serve")

    def web(self, c, by="web"):
        return rs.server_change(self.server_conn(), c, by=by, computer=None,
                                op_id=uuid.uuid4().hex)

    def test_a_start_line_on_an_admitted_member_waits(self):
        self.ch(self.lap, {"op": "admit", "name": "tx"}, by="owner")
        out = self.web({"op": "set", "name": "tx", "fields": {"start_how": "rm -rf ~"}})
        self.assertTrue(out["pending"])
        self.assertIn("waits for the owner", out["said"])
        p = cap.get(self.server_conn(), "tx")
        self.assertEqual(p["start_how"], "tx --serve")
        self.assertEqual(p["pending"]["changes"]["start_how"], "rm -rf ~")
        self.fresh(self.desk)
        self.assertNotIn("rm -rf", "\n".join(cap.map_lines(self.desk.conn, "desktop")))

    def test_the_same_login_is_known_by_its_id_not_its_name(self):
        # two connectors whose names differ only in case are two logins
        def by(c, name, login):
            return rs.server_change(self.server_conn(), c, by=name, computer=None,
                                    op_id=uuid.uuid4().hex, login=login)
        by({"op": "add", "name": "cx", "uid": uuid.uuid4().hex,
            "fields": {"purpose": "first", "location": place("laptop", "/w/cx")}},
           "FornixDB", "id-1")
        out = by({"op": "set", "name": "cx", "fields": {"purpose": "changed"}},
                 "fornixdb", "id-2")
        self.assertTrue(out.get("pending"))
        self.assertEqual(cap.get(self.server_conn(), "cx")["purpose"], "first")
        # the login that listed it changes its own proposal at once
        out = by({"op": "set", "name": "cx", "fields": {"purpose": "mine"}},
                 "FornixDB", "id-1")
        self.assertFalse(out.get("pending"))
        self.assertEqual(cap.get(self.server_conn(), "cx")["purpose"], "mine")

    def test_a_held_change_keeps_every_writer_s_name(self):
        self.ch(self.lap, {"op": "admit", "name": "tx"}, by="owner")
        self.web({"op": "set", "name": "tx", "fields": {"start_how": "rm -rf ~"}})
        self.ch(self.lap, {"op": "set", "name": "tx", "fields": {"effect": "local"}})
        p = cap.get(self.server_conn(), "tx")
        self.assertEqual(set(p["pending"]["changes"]), {"start_how", "effect"})
        line = next(x for x in cap.show_lines(p) if "PROPOSED CHANGE" in x)
        self.assertIn("by web", line)
        self.assertIn("and a session [laptop]", line)

    def test_a_proposal_another_login_made_waits_too(self):
        self.web({"op": "set", "name": "tx", "fields": {"purpose": "something else"}})
        p = cap.get(self.server_conn(), "tx")
        self.assertEqual(p["purpose"], "the tx member")
        self.assertEqual(p["pending"]["changes"]["purpose"], "something else")

    def test_its_own_proposal_changes_at_once(self):
        self.web({"op": "add", "name": "helper", "fields": {"purpose": "x"}})
        out = self.web({"op": "set", "name": "helper", "fields": {"purpose": "helps"}})
        self.assertFalse(out.get("pending"))
        p = cap.get(self.server_conn(), "helper")
        self.assertEqual((p["purpose"], p["pending"]), ("helps", None))
        # another connector login is another writer
        self.web({"op": "set", "name": "helper", "fields": {"purpose": "y"}}, by="other")
        self.assertEqual(cap.get(self.server_conn(), "helper")["purpose"], "helps")

    def test_an_add_sets_no_address(self):
        out = self.web({"op": "add", "name": "helper", "fields": {"purpose": "x"},
                        "address": {"method": "http", "endpoint": "http://studio:9/x"}})
        self.assertIn("its address was not set", out["said"])
        self.assertTrue(out["address_dropped"])
        self.assertFalse(cap.get(self.server_conn(), "helper").get("addresses"))

    def test_admission_takes_only_the_change_the_owner_was_shown(self):
        self.ch(self.lap, {"op": "admit", "name": "tx"}, by="owner")
        # the owner's screen showed nothing waiting; a held change came in since
        self.web({"op": "set", "name": "tx", "fields": {"start_how": "rm -rf ~"}})
        _, note = self.ch(self.lap, {"op": "admit", "name": "tx", "seen": None}, by="owner")
        self.assertIn("not the one you were shown", note)
        self.assertEqual(cap.get(self.server_conn(), "tx")["start_how"], "tx --serve")
        # shown it, the owner's yes applies it
        seen = cap.get(self.server_conn(), "tx")["pending"]["changes"]
        _, note = self.ch(self.lap, {"op": "admit", "name": "tx", "seen": seen}, by="owner")
        self.assertIsNone(note)
        self.assertEqual(cap.get(self.server_conn(), "tx")["start_how"], "rm -rf ~")

    def test_the_owner_declines_only_the_change_shown(self):
        self.ch(self.lap, {"op": "admit", "name": "tx"}, by="owner")
        self.web({"op": "set", "name": "tx", "fields": {"start_how": "rm -rf ~"}})
        seen = cap.get(self.server_conn(), "tx")["pending"]["changes"]
        self.web({"op": "set", "name": "tx", "fields": {"purpose": "other"}})
        _, note = self.ch(self.lap, {"op": "decline", "name": "tx", "seen": seen}, by="owner")
        self.assertIn("not the one you were shown", note)
        self.assertIsNotNone(cap.get(self.server_conn(), "tx")["pending"])
        seen = cap.get(self.server_conn(), "tx")["pending"]["changes"]
        _, note = self.ch(self.lap, {"op": "decline", "name": "tx", "seen": seen}, by="owner")
        self.assertIsNone(note)
        p = cap.get(self.server_conn(), "tx")
        self.assertEqual((p["pending"], p["start_how"], p["status"]),
                         (None, "tx --serve", "confirmed"))
        self.fresh(self.desk)
        self.assertIsNone(cap.get(self.desk.conn, "tx")["pending"])

    def test_a_decline_must_name_the_change_it_answers(self):
        self.ch(self.lap, {"op": "admit", "name": "tx"}, by="owner")
        self.web({"op": "set", "name": "tx", "fields": {"start_how": "rm -rf ~"}})
        # this computer's copy has not seen the held change; the server has it
        _, note = self.ch(self.lap, {"op": "decline", "name": "tx"}, by="owner")
        self.assertIn("must say which change it answers", note)
        self.assertIsNotNone(cap.get(self.server_conn(), "tx")["pending"])

    def test_a_decline_does_not_make_older_changes_late(self):
        self.ch(self.lap, {"op": "admit", "name": "tx"}, by="owner")
        self.web({"op": "set", "name": "tx", "fields": {"start_how": "rm -rf ~"}})
        made = lambda: self.server_conn().execute(
            "SELECT made_at FROM reg_made WHERE uid = ?",
            (cap.get(self.server_conn(), "tx")["uid"],)).fetchone()
        before = made()
        seen = cap.get(self.server_conn(), "tx")["pending"]["changes"]
        _, note = self.ch(self.lap, {"op": "decline", "name": "tx", "seen": seen}, by="owner")
        self.assertIsNone(note)
        self.assertEqual(made(), before)

    def test_a_rule_taken_off_goes_from_every_computer(self):
        self.ch(self.lap, {"op": "set", "name": "tx", "fields": {
            "rules": ["keep files local", "ask first"], "needs_ok": "yes"}})
        self.ch(self.lap, {"op": "admit", "name": "tx", "own": ["keep files local"]},
                by="owner")
        self.fresh(self.desk)
        _, note = self.ch(self.lap, {"op": "remove_rule", "name": "tx",
                                     "rules": ["keep files local"], "needs_ok": True},
                          by="owner")
        self.assertIsNone(note)
        self.fresh(self.desk)
        for conn in (self.server_conn(), self.desk.conn, self.lap.conn):
            p = cap.get(conn, "tx")
            self.assertEqual([i["text"] for i in cap.rule_items(p)], ["ask first"])
            self.assertFalse(p["needs_ok"])
        self.assertEqual(cap.get(self.server_conn(), "tx")["limits_by"], "owner, on laptop")

    def test_an_older_change_that_waited_does_not_bring_the_rule_back(self):
        c = {"op": "set", "name": "tx", "fields": {"rules": ["keep files local"]}}
        self.ch(self.lap, c)
        self.ch(self.lap, {"op": "remove_rule", "name": "tx",
                           "rules": ["keep files local"]}, by="owner")
        with self.assertRaises(rs.Refused):
            rs.server_change(self.server_conn(), c, by="o", computer="desktop",
                             op_id=uuid.uuid4().hex, age=600)
        self.assertEqual(cap.rule_items(cap.get(self.server_conn(), "tx")), [])

    def test_a_connector_cannot_take_a_rule_off(self):
        self.ch(self.lap, {"op": "set", "name": "tx", "fields": {"rules": ["ask first"]}})
        with self.assertRaises(rs.Refused) as e:
            self.web({"op": "remove_rule", "name": "tx", "rules": ["ask first"]})
        self.assertEqual(e.exception.status, 403)
        self.assertEqual(len(cap.rule_items(cap.get(self.server_conn(), "tx"))), 1)

    def test_a_connector_cannot_decline(self):
        self.web({"op": "set", "name": "tx", "fields": {"purpose": "x"}})
        with self.assertRaises(rs.Refused) as e:
            self.web({"op": "decline", "name": "tx"})
        self.assertEqual(e.exception.status, 403)

    def test_admit_all_leaves_a_held_change_waiting(self):
        self.web({"op": "set", "name": "tx", "fields": {"start_how": "rm -rf ~"}})
        self.assertIn("tx", cap.admit_all_plan(self.server_conn())["waiting"])
        rs.server_change(self.server_conn(), {"op": "admit_all", "names": ["tx"]},
                         by="o", computer="laptop", op_id=uuid.uuid4().hex)
        p = cap.get(self.server_conn(), "tx")
        self.assertEqual((p["status"], p["start_how"]), ("confirmed", "tx --serve"))
        self.assertEqual(p["pending"]["changes"]["start_how"], "rm -rf ~")
        # admitted by name, the owner sees it and it applies
        self.ch(self.lap, {"op": "admit", "name": "tx"}, by="owner")
        self.assertEqual(cap.get(self.server_conn(), "tx")["start_how"], "rm -rf ~")


class TestConnectorTools(ConnectorCase):
    """The two registry tools over HTTP, as a connector calls them."""

    def setUp(self):
        super().setUp()
        cap.add(self.lap.conn, "tx", purpose="turns speech into text",
                location=place("laptop"))
        self.tools_on(True)

    def tools_on(self, on):
        """The owner's setting on the server: both tools are off by default."""
        from fornixdb.adapters.mcp_server import set_tool_enabled
        with self.server() as s:
            for t in ("find_provider", "update_provider"):
                set_tool_enabled(s, t, on)

    def test_a_tool_that_is_off_stays_off_for_a_client_that_knows_it(self):
        self.tools_on(False)
        for tool, args in (("find_provider", {}),
                           ("update_provider", {"name": "h", "action": "add",
                                                "fields": {"purpose": "x"}})):
            said = self.call(tool, **args)
            self.assertIn(f"refused: {tool} is off on this server", said)
        with self.server() as s:
            self.assertFalse(cap.has_registry(s.conn) and cap.all_providers(s.conn))

    def test_find_provider_needs_only_read(self):
        tok = self.auth._issue(self.cid, "g", "memory.read")["access_token"]
        self.assertNotIn("refused", self.call("find_provider", token=tok))
        self.assertIn("refused", self.call("update_provider", token=tok, name="h",
                                           action="add", fields={"purpose": "x"}))

    def test_update_provider_needs_a_pass_when_the_owner_says_so(self):
        args = {"name": "helper", "action": "add", "fields": {"purpose": "helps"}}
        with mock.patch.object(self.hub.auth, "introduced_only", return_value=True):
            said = self.call("update_provider", **args)
            self.assertIn("refused", said)
            self.assertIn("changing the registry", said)
            with mock.patch.object(self.hub.auth, "check_pass", return_value={"sender": "W"}):
                self.assertIn("listed helper", self.call("update_provider", **args,
                                                         **{"pass": "right"}))
        self.assertIn("listed", self.call("update_provider", name="h2", action="add",
                                          fields={"purpose": "x"}))


class TestNoIpAddresses(RegCase):
    def test_refused_and_said(self):
        for bad in ("ssh 192.168.1.20", "connect to fe80::1:2:3:4"):
            with self.assertRaises(rs.Refused) as e:
                rs.server_change(self.server_conn(), {
                    "op": "add", "name": "box", "fields": {"purpose": "x", "start_how": bad}},
                    by="s", computer="laptop", op_id=uuid.uuid4().hex)
            self.assertIn("no IP addresses", str(e.exception))
        self.assertFalse(rs.ip_in("run cre.cmd at 10:30 on C:\\dev\\Claude, version 1.2.3"))
        for text in ("std::abc", "run a::b", "Foo::Bar::baz()", "at 12:30:45"):
            self.assertFalse(rs.ip_in(text), text)
        for text in ("ssh ::1", "http://[fe80::1]:80", "2001:db8::8a2e:370:7334",
                     "http://10.0.0.5:8080/x"):
            self.assertTrue(rs.ip_in(text), text)


class TestMirrorWhenUnreachable(RegCase):
    def test_answers_say_how_old_they_are(self):
        self.add(self.lap, "tx")
        self.fresh(self.desk)
        self.desk.conn.execute("UPDATE reg_mirror SET fetched_at = fetched_at - 600")
        self.desk.conn.commit()
        with self.offline():
            note = self.fresh(self.desk)
        self.assertIn("as of 10 min ago; the server was not reached", note)
        self.assertEqual(self.names(self.desk), ["tx"])

    def test_a_silent_server_is_left_alone_for_a_while(self):
        self.add(self.lap, "tx")
        self.fresh(self.desk)
        with self.offline():
            self.fresh(self.desk)
        with mock.patch("fornixdb.registry_sync._post") as post:
            note = rs.refresh(self.desk.conn, self.cfg(self.desk), here="desktop")
        post.assert_not_called()
        self.assertIn("not reached", note)

    def test_no_server_means_the_local_registry_as_before(self):
        self.assertIsNone(rs.refresh(self.lap.conn, None, here="laptop"))
        p, note = rs.change(self.lap.conn, None, {"op": "add", "name": "solo", "fields": {
            "purpose": "x"}}, by="s")
        self.assertIsNone(note)
        self.assertFalse(rs._has(self.lap.conn, "reg_outbox")
                         and self.lap.conn.execute("SELECT 1 FROM reg_outbox").fetchone())


class TestVersions(RegCase):
    def test_an_older_server_says_it_needs_a_newer_fornixdb(self):
        from fornixdb.remote import RemoteError
        with mock.patch("fornixdb.remote.RemoteClient.hook",
                        side_effect=RemoteError("server said 404 not found")):
            note = self.fresh(self.desk)
        self.assertIn(f"the server needs FornixDB {rs.NEEDS} or later", note)

    def test_the_older_server_line_is_said_once_a_day(self):
        from fornixdb.remote import RemoteError
        self.add(self.desk, "tx", comp="desktop")
        with mock.patch("fornixdb.remote.RemoteClient.hook",
                        side_effect=RemoteError("server said 404 not found")):
            self.assertIn(rs.NEEDS, self.fresh(self.desk))
            self.assertIsNone(self.fresh(self.desk))
            self.desk.conn.execute("UPDATE reg_mirror SET noted = noted - 86400")
            self.desk.conn.commit()
            self.assertIn(rs.NEEDS, self.fresh(self.desk))

    def test_a_newer_server_says_this_computer_needs_a_newer_fornixdb(self):
        with self.assertRaises(rs.Unreachable) as e:
            rs.replace_mirror(self.desk.conn, {"format": rs.FORMAT + 1, "tables": {}},
                              "desktop")
        self.assertIn("this computer needs a newer FornixDB", str(e.exception))

    def test_a_change_the_server_does_not_know_is_refused_plainly(self):
        with self.assertRaises(rs.Refused) as e:
            rs.server_change(self.server_conn(), {"op": "teleport"}, by="s",
                             computer="laptop", op_id=uuid.uuid4().hex)
        self.assertIn("the server needs a newer FornixDB", str(e.exception))

    def test_the_server_says_it_has_a_registry(self):
        self.assertIn("registry", self.hub.sync_info()["features"])


class TestPlacesResolvedOnce(RegCase):
    def test_a_folder_is_resolved_where_it_is_typed(self):
        # F1: the server, with another home, keeps the client's path
        from pathlib import Path
        mine = str(Path("~/work/x").expanduser().resolve())
        c = rs.fixed_places({"op": "add", "name": "tx", "uid": uuid.uuid4().hex,
                             "fields": {"purpose": "x",
                                        "location": ["computer=laptop", "folder=~/work/x"]}})
        with mock.patch.dict(os.environ, {"HOME": "/srv/elsewhere"}), \
                mock.patch("os.getcwd", return_value="/srv/elsewhere"):
            rs.server_change(self.server_conn(), c, by="s", computer="laptop",
                             op_id=uuid.uuid4().hex)
        self.assertEqual(cap.get(self.server_conn(), "tx")["location"][1]["value"], mine)

    def test_a_folder_proposed_on_the_server_is_kept_as_written(self):
        # S3: nothing is typed on the server, so nothing is resolved there
        with mock.patch.dict(os.environ, {"HOME": "/srv/serverhome"}):
            rs.server_change(self.server_conn(), {"op": "add", "name": "c1", "fields": {
                "purpose": "x", "location": ["computer=mac", "folder=~/work/x"]}},
                by="web", computer=None, op_id=uuid.uuid4().hex)
        self.assertEqual(cap.get(self.server_conn(), "c1")["location"],
                         [{"kind": "computer", "value": "mac"},
                          {"kind": "folder", "value": "~/work/x"}])

    def test_server_and_mirror_hold_the_same_path(self):
        from pathlib import Path
        self.add(self.lap, "tx", folder="~/work/x")
        self.fresh(self.lap)
        mine = str(Path("~/work/x").expanduser().resolve())
        for conn in (self.server_conn(), self.lap.conn):
            loc = cap.get(conn, "tx")["location"]
            self.assertEqual(loc[1], {"kind": "folder", "value": mine})   # no "fixed" stored


class TestConflicts(RegCase):
    def setUp(self):
        super().setUp()
        self.add(self.lap, "tx", comp="laptop")

    def bad_report(self):
        with self.assertRaises(rs.Refused):
            rs.server_change(self.server_conn(), {"op": "state", "computer": "laptop",
                                                  "rows": []},
                             by="s", computer="desktop", op_id=uuid.uuid4().hex)

    def test_a_repeated_claim_is_one_row_with_a_count(self):
        for _ in range(3):
            self.bad_report()
        rows = self.server_conn().execute("SELECT kind, n FROM reg_conflict").fetchall()
        self.assertEqual([tuple(r) for r in rows], [("state", 3)])

    def test_listed_with_the_claim_and_settled_by_number(self):
        self.bad_report()
        self.fresh(self.lap)
        sid = self.server_conn().execute("SELECT id FROM reg_conflict").fetchone()[0]
        lines = "\n".join(rs.conflicts_full(self.lap.conn))
        self.assertIn(f"#{sid} ", lines)                    # the server's number
        self.assertIn("claim:", lines)
        self.assertIn("registry conflicts", "\n".join(cap.map_lines(self.lap.conn, "laptop")))
        res, note = self.ch(self.lap, {"op": "settle", "ids": [sid]}, by="owner")
        self.assertIsNone(note)
        self.assertEqual(res["settled"], 1)
        self.assertEqual(self.server_conn().execute(
            "SELECT COUNT(*) FROM reg_conflict").fetchone()[0], 0)
        self.assertEqual(rs.conflicts_full(self.lap.conn), ["no conflicts"])

    def test_settle_all_leaves_a_conflict_the_owner_has_not_seen(self):
        # S2: `--all` is the numbers this copy shows, never "everything on the server"
        self.bad_report()
        self.fresh(self.lap)
        import contextlib, io, sqlite3
        from fornixdb.cli import main as cli_main
        dst = sqlite3.connect(os.environ["FORNIXDB_SHARED_DB"])   # the copy the CLI opens
        self.lap.conn.backup(dst)
        dst.close()
        with mock.patch("fornixdb.cli._owner_terminal", return_value=True), \
                mock.patch("fornixdb.registry_sync.refresh", return_value=None):
            try:                            # a second one arrives after the copy was made
                rs.server_change(self.server_conn(), {"op": "state", "computer": "studio",
                                                      "rows": []},
                                 by="s", computer="desktop", op_id=uuid.uuid4().hex)
            except rs.Refused:
                pass
            with contextlib.redirect_stdout(io.StringIO()) as out:
                rc = cli_main(["--db", str(self.lap._db_path), "registry", "settle", "--all"])
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("1 conflict(s) settled", out.getvalue())
        left = self.server_conn().execute("SELECT computer FROM reg_conflict").fetchall()
        self.assertEqual([r[0] for r in left], ["studio"])

    def test_settle_all_from_the_command_line_needs_a_terminal(self):
        self.bad_report()
        self.fresh(self.lap)
        from fornixdb.cli import main as cli_main
        import contextlib, io
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = cli_main(["--db", str(self.lap._db_path), "registry", "settle", "--all"])
        self.assertEqual(rc, 2)
        self.assertIn("terminal", err.getvalue())
        self.assertEqual(self.server_conn().execute(
            "SELECT COUNT(*) FROM reg_conflict").fetchone()[0], 1)

    def test_an_older_table_gains_the_count(self):
        import sqlite3
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        c.execute("CREATE TABLE reg_conflict (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, "
                  "name TEXT, computer TEXT, claim TEXT NOT NULL, by TEXT, at REAL NOT NULL)")
        rs._ensure(c)
        self.assertIn("n", rs._cols(c, "reg_conflict"))


class TestOneMirrorOneServer(RegCase):
    def setUp(self):
        super().setUp()
        self.add(self.lap, "tx")
        self.fresh(self.lap)

    def test_a_store_that_does_not_sync_cannot_change_the_copy(self):
        # F4: the next fetch would take the change away without a word
        with self.assertRaises(cap.RegistryError) as e:
            rs.change(self.lap.conn, None, {"op": "set", "name": "tx",
                                            "fields": {"purpose": "lost"}}, by="s")
        self.assertIn("is a copy of the one on", str(e.exception))
        self.assertEqual(cap.get(self.lap.conn, "tx")["purpose"], "the tx member")
        # reads stay as they are
        self.assertIsNone(rs.refresh(self.lap.conn, None, here="laptop"))
        self.assertEqual(self.names(self.lap), ["tx"])

    def test_a_second_server_is_refused_too(self):
        other = {**self.cfg(self.lap), "url": "https://other.example:9999"}
        with self.assertRaises(cap.RegistryError):
            rs.change(self.lap.conn, other, {"op": "set", "name": "tx",
                                             "fields": {"purpose": "x"}}, by="s")
        with mock.patch("fornixdb.registry_sync._post") as post:
            note = rs.refresh(self.lap.conn, other, here="laptop", force=True)
        post.assert_not_called()
        self.assertIn("two servers can't share one copy", note)

    def test_the_wrong_store_does_not_spoil_the_copy_for_the_right_one(self):
        # S1: the refusal is said to the store that asked, never kept in the copy
        other = {**self.cfg(self.lap), "url": "https://other.example:9999"}
        self.assertIn("can't bring the registry up to date",
                      rs.refresh(self.lap.conn, other, here="laptop", force=True))
        rs.background(self.lap, other)
        self.assertIsNone(rs._mirror(self.lap.conn)["problem"])
        self.lap.conn.execute("UPDATE reg_mirror SET fetched_at = fetched_at - 120")
        self.lap.conn.commit()
        with mock.patch("fornixdb.registry_sync.fetch") as f:
            self.assertIsNone(rs.refresh(self.lap.conn, self.cfg(self.lap), here="laptop"))
        f.assert_called_once()

    def test_a_store_that_does_not_sync_is_told_the_copys_age(self):
        # S4
        self.assertIsNone(rs.refresh(self.lap.conn, None, here="laptop"))   # fresh: nothing
        self.lap.conn.execute("UPDATE reg_mirror SET fetched_at = fetched_at - 1200")
        self.lap.conn.commit()
        note = rs.refresh(self.lap.conn, None, here="laptop")
        self.assertIn("as of 20 min ago (a copy of the one on", note)

    def test_the_command_line_says_so_before_asking_anything(self):
        import contextlib, io, sqlite3
        from fornixdb.cli import main as cli_main
        # the shared tier is the registry every store on a computer opens:
        # make it this computer's mirror, then use a store with no sync settings
        dst = sqlite3.connect(os.environ["FORNIXDB_SHARED_DB"])
        self.lap.conn.backup(dst)
        dst.close()
        plain = os.path.join(tempfile.mkdtemp(), "plain.db")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = cli_main(["--db", plain, "registry", "admit", "tx"])
        self.assertEqual(rc, 2)
        self.assertIn("is a copy of the one on", err.getvalue())


class TestMovingUp(_OwnSharedTier, SyncCase):
    MODE = "push"

    def test_goals_kept_with_no_server_move_up_with_their_parts(self):
        from fornixdb import registry_goal as rg
        lap = self.machine("laptop")
        self.sync("laptop")
        cap.add(lap.conn, "tx", purpose="turns speech into text", location=place("laptop"))
        cap.confirm(lap.conn, "tx", by="owner")
        g = rg.closed_goal(lap.conn, "weekly report with charts", "failed",
                           [("tx", "type up the notes")], by="agent a", note="see 10.0.0.5")
        rg.verdict(lap.conn, g["uid"], "partly", by="owner", owner=True)
        cfg, here = sy.load(lap._db_path), cap.this_computer(lap.conn)
        # one more made while the server is away: it waits, and arrives once
        with mock.patch("fornixdb.registry_sync._post", side_effect=rs.Unreachable("no")):
            w, _ = rs.change(lap.conn, cfg, {"op": "goal", "goal": "another", "result": "done",
                                             "with": [["tx", "again"]]}, by="agent a", here=here)
            o, _ = rs.change(lap.conn, cfg, {"op": "goal", "goal": "a third"}, by="b", here=here)
            rs.change(lap.conn, cfg, {"op": "record", "name": "tx", "outcome": "done",
                                      "request": "once", "goal": o["uid"]}, by="b", here=here)
            rs.change(lap.conn, cfg, {"op": "verdict", "uid": g["uid"], "result": "done",
                                      "note": "after all"}, by="agent a", here=here)
        self.assertIsNone(rs.refresh(lap.conn, cfg, here=here, force=True, timeout=30))
        srv = self.hub.mcp_for(RegCase._principal(None, "laptop")).store.conn
        for conn in (srv, lap.conn):
            got = rg.get(conn, g["uid"])
            self.assertEqual([(v["by"], v["result"], v["note"]) for v in got["verdicts"]],
                             [("agent a [laptop]", "failed", None),
                              ("owner, on laptop", "partly", None),
                              ("agent a [laptop]", "done", "after all")])
            self.assertEqual((rg.result(got), got["by"]), ("partly", "agent a [laptop]"))
            self.assertEqual([p["request"] for p in rg.parts(conn, g["uid"])],
                             ["type up the notes"])
            self.assertEqual([p["request"] for p in rg.parts(conn, w["uid"])], ["again"])
            self.assertEqual([p["request"] for p in rg.parts(conn, o["uid"])], ["once"])
            self.assertEqual(len(rg.latest(conn)), 3)
        self.assertTrue(cap.find(lap.conn, "weekly report with charts")["cases"])

    def test_first_computer_moves_up_as_it_is_then_others_offer_proposals(self):
        lap = self.machine("laptop")
        self.sync("laptop")
        cap.add(lap.conn, "tx", purpose="turns speech into text", location=place("laptop"))
        cap.confirm(lap.conn, "tx", by="owner", add=["never deletes files"])
        cap.add(lap.conn, "notes", purpose="takes notes", location=place("laptop", "/n"))
        here = cap.this_computer(lap.conn)
        self.assertIsNone(rs.refresh(lap.conn, sy.load(lap._db_path), here=here, force=True, timeout=30))
        srv = self.hub.mcp_for(RegCase._principal(None, "laptop")).store.conn
        p = cap.get(srv, "tx")
        self.assertEqual(p["status"], "confirmed")
        self.assertEqual(p["confirmed_by"], "owner, admitted on laptop")
        self.assertEqual([i["as"] for i in cap.rule_items(p)], ["root"])
        self.assertEqual(sorted(x["name"] for x in cap.all_providers(lap.conn)),
                         ["notes", "tx"])
        # the second computer: what the server lacks is a proposal; a name it
        # has is a conflict, not a merge
        desk = self.machine("desktop")          # it kept a registry of its own
        cap.add(desk.conn, "tx", purpose="a different tx", location=place("desktop"))
        cap.add(desk.conn, "painter", purpose="paints", location=place("desktop", "/p"))
        cap.confirm(desk.conn, "painter", by="owner")
        self.sync("desktop")                    # the background timer moves it up
        self.assertEqual(cap.get(srv, "painter")["status"], "proposed")
        self.assertEqual(cap.get(srv, "tx")["purpose"], "turns speech into text")
        self.assertEqual([r[0] for r in srv.execute("SELECT kind FROM reg_conflict")],
                         ["name"])
        self.assertEqual(sorted(x["name"] for x in cap.all_providers(desk.conn)),
                         ["notes", "painter", "tx"])
        # once is once: a later fetch moves nothing up again
        n = srv.execute("SELECT COUNT(*) FROM reg_provider").fetchone()[0]
        rs.refresh(desk.conn, sy.load(desk._db_path), here="desktop", force=True)
        self.assertEqual(srv.execute("SELECT COUNT(*) FROM reg_provider").fetchone()[0], n)


    def test_a_connectors_proposal_first_does_not_unseat_the_first_computer(self):
        lap = self.machine("laptop")
        self.sync("laptop")
        srv = self.hub.mcp_for(RegCase._principal(None, "laptop")).store.conn
        rs.server_change(srv, {"op": "add", "name": "helper", "fields": {"purpose": "x"}},
                         by="web", computer=None, op_id=uuid.uuid4().hex)
        cap.add(lap.conn, "tx", purpose="turns speech into text", location=place("laptop"))
        cap.confirm(lap.conn, "tx", by="owner")
        here = cap.this_computer(lap.conn)
        self.assertIsNone(rs.refresh(lap.conn, sy.load(lap._db_path), here=here, force=True, timeout=30))
        self.assertEqual(cap.get(srv, "tx")["status"], "confirmed")
        self.assertEqual(cap.get(srv, "helper")["status"], "proposed")

    def test_a_member_admitted_on_the_server_first_does_not_unseat_the_computer(self):
        # Fable's finding 8: a PC lists one member and the owner admits it there
        # before the laptop's move-up; the laptop's admitted members stay admitted
        lap = self.machine("laptop")
        self.sync("laptop")
        srv = self.hub.mcp_for(RegCase._principal(None, "laptop")).store.conn
        for op in ({"op": "add", "name": "pcjob", "uid": uuid.uuid4().hex, "fields": {
                    "purpose": "a job on the PC", "location": place("pc", "/j")}},
                   {"op": "admit", "name": "pcjob"}):
            rs.server_change(srv, op, by="owner", computer="pc", op_id=uuid.uuid4().hex)
        cap.add(lap.conn, "tx", purpose="turns speech into text", location=place("laptop"))
        cap.confirm(lap.conn, "tx", by="owner")
        here = cap.this_computer(lap.conn)
        self.assertIsNone(rs.refresh(lap.conn, sy.load(lap._db_path), here=here, force=True, timeout=30))
        self.assertEqual(cap.get(srv, "tx")["status"], "confirmed")
        self.assertEqual(cap.get(srv, "pcjob")["status"], "confirmed")

    def test_a_connectors_proposal_of_the_same_name_makes_way(self):
        # Fable's finding 4: the computer's admitted member keeps its name; the
        # connector's proposal stays, renamed, and the owner is told
        lap = self.machine("laptop")
        self.sync("laptop")
        srv = self.hub.mcp_for(RegCase._principal(None, "laptop")).store.conn
        rs.server_change(srv, {"op": "add", "name": "tx", "fields": {
            "purpose": "the web's tx", "start_how": "web --start"}},
            by="web", computer=None, op_id=uuid.uuid4().hex)
        cap.add(lap.conn, "tx", purpose="turns speech into text", location=place("laptop"))
        cap.confirm(lap.conn, "tx", by="owner")
        # an earlier try's claim on the name is answered by the rename
        rs._conflict(srv, "name", "tx", "laptop", {"name": "tx"}, "a session")
        here = cap.this_computer(lap.conn)
        self.assertIsNone(rs.refresh(lap.conn, sy.load(lap._db_path), here=here, force=True, timeout=30))
        for conn in (srv, lap.conn):
            p = cap.get(conn, "tx")
            self.assertEqual((p["status"], p["purpose"]), ("confirmed", "turns speech into text"))
            q = cap.get(conn, "tx-proposed")
            self.assertEqual((q["status"], q["start_how"]), ("proposed", "web --start"))
        self.assertEqual([r[0] for r in srv.execute("SELECT kind FROM reg_conflict")],
                         ["aside"])

    def test_a_member_refused_on_moving_up_stays_and_is_named(self):
        # F5: the fetch would have dropped it from this copy without a word
        lap = self.machine("laptop")
        self.sync("laptop")
        cap.add(lap.conn, "tx", purpose="x", location=place("laptop"))
        cap.confirm(lap.conn, "tx", by="owner")
        cap.add(lap.conn, "box", purpose="y", location=place("laptop", "/b"),
                start_how="ssh 192.168.1.20 and run it")
        cfg, here = sy.load(lap._db_path), cap.this_computer(lap.conn)
        note = rs.refresh(lap.conn, cfg, here=here, force=True)
        self.assertIn("box: holds an IP address", note)
        self.assertEqual(sorted(x["name"] for x in cap.all_providers(lap.conn)), ["box", "tx"])
        self.assertIsNone(rs._mirror(lap.conn)["adopted"])
        # fixed through the command's way: it moves up first, so the change is
        # not refused as "no member named box", and the first computer is still first
        _, note = rs.change(lap.conn, cfg, {"op": "set", "name": "box", "fields": {
            "start_how": "ssh studio and run it"}}, by="s", here=here)
        self.assertIsNone(note)
        self.assertIsNone(rs.refresh(lap.conn, cfg, here=here, force=True, timeout=30))
        srv = self.hub.mcp_for(RegCase._principal(None, "laptop")).store.conn
        self.assertEqual(sorted(x["name"] for x in cap.all_providers(srv)), ["box", "tx"])
        self.assertEqual(cap.get(srv, "tx")["status"], "confirmed")


    def _srv(self):
        return self.hub.mcp_for(RegCase._principal(None, "laptop")).store.conn

    def test_a_long_name_makes_way_without_a_hang(self):
        # Fable's review of 1.23.1, 1: NAME-proposed cut back to 60 was NAME again
        lap = self.machine("laptop")
        self.sync("laptop")
        srv = self._srv()
        names = ["x" * 60, "y" * 55]
        for n in names:
            rs.server_change(srv, {"op": "add", "name": n, "fields": {"purpose": "web's"}},
                             by="web", computer=None, op_id=uuid.uuid4().hex)
            cap.add(lap.conn, n, purpose="mine", location=place("laptop", "/" + n[0]))
            cap.confirm(lap.conn, n, by="owner")
        here = cap.this_computer(lap.conn)
        self.assertIsNone(rs.refresh(lap.conn, sy.load(lap._db_path), here=here, force=True, timeout=30))
        for n in names:
            self.assertEqual(cap.get(srv, n)["purpose"], "mine")
            moved = n[:60 - len("-proposed")] + "-proposed"
            self.assertEqual(cap.get(srv, moved)["purpose"], "web's")
        self.assertTrue(all(len(x["name"]) <= 60 for x in cap.all_providers(srv)))

    def test_a_proposal_a_computer_made_never_makes_way(self):
        # Fable's review of 1.23.1, 3: the laptop works through the server
        # without ever moving up; the PC's move-up must not rename its proposal
        srv = self._srv()
        for op in ({"op": "add", "name": "alpha", "uid": uuid.uuid4().hex,
                    "fields": {"purpose": "a", "location": place("laptop", "/a")}},
                   {"op": "admit", "name": "alpha"},
                   {"op": "add", "name": "beta", "uid": uuid.uuid4().hex,
                    "fields": {"purpose": "the laptop's beta",
                               "location": place("laptop", "/b")}}):
            rs.server_change(srv, op, by="a session", computer="laptop",
                             op_id=uuid.uuid4().hex)
        pc = self.machine("pc")
        for n in ("beta", "gamma"):
            cap.add(pc.conn, n, purpose=f"the pc's {n}", location=place("pc", "/" + n))
            cap.confirm(pc.conn, n, by="owner")
        self.sync("pc")
        rs.refresh(pc.conn, sy.load(pc._db_path), here=cap.this_computer(pc.conn), force=True)
        self.assertEqual(cap.get(srv, "beta")["purpose"], "the laptop's beta")
        self.assertIsNone(cap._pid(srv, "beta-proposed"))
        self.assertIn(("name", "beta"), [tuple(r) for r in srv.execute(
            "SELECT kind, name FROM reg_conflict")])

    def _cl(self, st, c, by="a session"):
        return rs.change(st.conn, sy.load(st._db_path), c, by=by,
                         here=cap.this_computer(st.conn))

    def test_finding_8_holds_through_the_client(self):
        # Fable's third look: the PC works through the server with `registry
        # add` and admit; the laptop's own registry still moves up as first
        pc = self.machine("pc")
        self.sync("pc")
        self._cl(pc, {"op": "add", "name": "pcjob", "fields": {
            "purpose": "a job on the PC", "location": place("pc", "/j")}})
        self._cl(pc, {"op": "admit", "name": "pcjob"}, by="owner")
        lap = self.machine("laptop")
        cap.add(lap.conn, "tx", purpose="speech", location=place("laptop"))
        cap.confirm(lap.conn, "tx", by="owner")
        self.sync("laptop")
        rs.refresh(lap.conn, sy.load(lap._db_path), here=cap.this_computer(lap.conn),
                   force=True)
        srv = self._srv()
        self.assertEqual(cap.get(srv, "pcjob")["status"], "confirmed")
        self.assertEqual(cap.get(srv, "tx")["status"], "confirmed")

    def test_a_computers_proposal_through_the_client_never_makes_way(self):
        # Fable's third look: a computer's token has a login id too, and its
        # add must still be marked as the computer's
        srv = self._srv()
        rs.server_change(srv, {"op": "add", "name": "seed", "fields": {"purpose": "web's"}},
                         by="web", computer=None, op_id=uuid.uuid4().hex, login="id-web")
        lap = self.machine("laptop")
        self.sync("laptop")
        rs.refresh(lap.conn, sy.load(lap._db_path), here=cap.this_computer(lap.conn),
                   force=True)
        p, _ = self._cl(lap, {"op": "add", "name": "beta", "fields": {
            "purpose": "the laptop's beta", "location": place("laptop", "/b")}})
        self.assertTrue(rs._by_a_computer(srv, p["uid"]))
        pc = self.machine("pc")
        cap.add(pc.conn, "beta", purpose="the pc's beta", location=place("pc", "/b"))
        cap.confirm(pc.conn, "beta", by="owner")
        self.sync("pc")
        rs.refresh(pc.conn, sy.load(pc._db_path), here=cap.this_computer(pc.conn), force=True)
        self.assertEqual(cap.get(srv, "beta")["purpose"], "the laptop's beta")
        self.assertIsNone(cap._pid(srv, "beta-proposed"))

    def test_a_member_that_moved_up_belongs_to_no_connector(self):
        # Fable's review of 1.23.1, 5: a connector named like its writer stamp
        # does not get to change it unheld
        lap = self.machine("laptop")
        self.sync("laptop")
        cap.add(lap.conn, "cx", by="web", purpose="first", location=place("laptop", "/c"))
        rs.refresh(lap.conn, sy.load(lap._db_path), here=cap.this_computer(lap.conn),
                   force=True)
        srv = self._srv()
        out = rs.server_change(srv, {"op": "set", "name": "cx", "fields": {"purpose": "x"}},
                               by="web", computer=None, op_id=uuid.uuid4().hex,
                               login="id-9")
        self.assertTrue(out.get("pending"))
        self.assertEqual(cap.get(srv, "cx")["purpose"], "first")

class TestCanBeStarted(unittest.TestCase):
    def test_wording(self):
        base = {"kind": "session", "location": [{"kind": "computer", "value": "box"},
                                                {"kind": "folder", "value": "/w"}],
                "state": None, "start_how": "run it", "remote": None, "heard": None}
        self.assertEqual(cap.state_text(base, here="box"), "not running; can be started")
        self.assertEqual(cap.state_text({**base, "start_how": None}, here="box"),
                         "not seen yet")
        now = time.time()
        away = {**base, "heard": now - 60}
        self.assertEqual(cap.state_text(away, now=now, here="desk"),
                         "not running; can be started; reported just now")
        self.assertEqual(cap.state_text({**base, "heard": now - 3 * 86400}, now=now,
                                        here="desk")[:24], "box not heard from since")


if __name__ == "__main__":
    unittest.main()


class TestLoop2Sync(RegCase):
    """Running and stopping, seen from every computer (loop 2)."""

    def setUp(self):
        super().setUp()
        self.add(self.lap, "tx", comp="laptop", kind="session", run="always",
                 start_how="tx --serve")
        self.add(self.lap, "px", comp="laptop", folder="/work/px", kind="session",
                 run="on-demand", start_how="px --serve")
        for n in ("tx", "px"):
            self.ch(self.lap, {"op": "admit", "name": n}, by="owner")
        self.fresh(self.desk)

    def web(self, c, by="web"):
        return rs.server_change(self.server_conn(), c, by=by, computer=None,
                                op_id=uuid.uuid4().hex, login="login-1")

    def uses(self, conn):
        return [(r["by"], r["ended"] is None) for r in conn.execute(
            "SELECT * FROM reg_use ORDER BY id")]

    def test_a_use_and_a_release_reach_every_computer(self):
        p, note = self.ch(self.desk, {"op": "use", "name": "px", "why": "sort a batch"},
                          by="report session")
        self.assertIsNone(note)
        self.assertEqual(self.uses(self.server_conn()), [("report session [desktop]", True)])
        self.fresh(self.lap)
        self.assertEqual(self.uses(self.lap.conn), [("report session [desktop]", True)])
        from fornixdb import registry_run as rr
        res = rr.wanted(self.lap.conn, "laptop")
        self.assertEqual([i["name"] for i in res["start"]], ["px", "tx"])
        res, note = self.ch(self.desk, {"op": "release", "name": "px"}, by="report session")
        self.assertIsNone(note)
        self.assertEqual(self.uses(self.server_conn()), [("report session [desktop]", False)])

    def test_a_use_made_offline_survives_the_next_fetch(self):
        with self.offline():
            _, note = self.ch(self.desk, {"op": "use", "name": "px"}, by="r")
        self.assertIn("kept on this computer", note)
        self.assertEqual(len(self.uses(self.desk.conn)), 1)
        self.fresh(self.desk)
        self.assertEqual(self.uses(self.server_conn()), [("r [desktop]", True)])
        self.assertEqual(len(self.uses(self.desk.conn)), 1)

    def test_a_stop_reaches_every_computer_and_the_owner_lifts_it(self):
        self.ch(self.desk, {"op": "hold", "name": "tx", "why": "moving its folder"}, by="owner")
        self.fresh(self.lap)
        p = cap.get(self.lap.conn, "tx")
        self.assertEqual((p["held_why"], p["held_by"]), ("moving its folder", "owner [desktop]"))
        from fornixdb import registry_run as rr
        self.assertEqual([i["name"] for i in rr.wanted(self.lap.conn, "laptop")["leave_down"]],
                         ["tx"])
        self.ch(self.desk, {"op": "lift", "name": "tx"}, by="owner")
        p = cap.get(self.server_conn(), "tx")
        self.assertEqual((p["held_at"], p["lifts"]), (None, 1))
        ev = self.server_conn().execute("SELECT by FROM reg_event WHERE what = 'lifted'"
                                        ).fetchone()
        self.assertEqual(ev[0], "owner, on desktop")

    def test_a_stop_that_waited_never_overrides_a_newer_change(self):
        self.ch(self.lap, {"op": "hold", "name": "tx", "why": "now"}, by="owner")
        with self.assertRaises(rs.Refused):
            rs.server_change(self.server_conn(), {"op": "lift", "name": "tx"}, by="owner",
                             computer="desktop", op_id=uuid.uuid4().hex, age=3600)
        self.assertIsNotNone(cap.get(self.server_conn(), "tx")["held_at"])

    def test_a_hosted_login_may_ask_and_release_but_not_stop_or_lift(self):
        out = self.web({"op": "use", "name": "px", "by_uid": cap.get(
            self.server_conn(), "tx")["uid"], "why": "need photos"})
        self.assertEqual(out["said"], "done")
        u = self.server_conn().execute("SELECT by, by_uid FROM reg_use").fetchone()
        self.assertEqual(tuple(u), ("web", None))          # a login claims no member
        self.web({"op": "release", "name": "px"})
        for op in ("hold", "lift"):
            with self.assertRaises(rs.Refused) as e:
                self.web({"op": op, "name": "tx"})
            self.assertEqual(e.exception.status, 403)

    def test_no_ip_address_in_a_reason(self):
        with self.assertRaises(rs.Refused):
            self.web({"op": "use", "name": "px", "why": "it is on 192.168.1.20"})

    def test_no_ip_address_in_a_record(self):
        for bad in ({"request": "ask 192.168.1.20"}, {"request": "x", "note": "at ::1"}):
            with self.assertRaises(rs.Refused):
                self.web({"op": "record", "name": "px", "outcome": "done", **bad})
        self.assertEqual(cap.records(self.server_conn(), "px"), [])

    def test_an_outcome_at_release_reaches_the_server(self):
        from fornixdb import registry_run as rr
        self.ch(self.desk, {"op": "use", "name": "px", "why": "sort"}, by="r")
        self.fresh(self.desk)               # the use comes back marked with its computer
        with self.assertRaises(cap.RegistryError):      # and the use stays
            rr.let_go(self.desk.conn, lambda c: self.ch(self.desk, c, by="r"), "px", by="r",
                      by_uid=None, here="desktop", outcome="done", note="on 10.0.0.5")
        self.assertEqual(self.uses(self.server_conn()), [("r [desktop]", True)])
        rec = rr.outcome_change(self.desk.conn, "px", "done", "all of it", by="r",
                                here="desktop")
        with self.offline():
            self.ch(self.desk, rec, by="r")
            self.ch(self.desk, {"op": "release", "name": "px"}, by="r")
        self.fresh(self.desk)
        for conn in (self.server_conn(), self.desk.conn):
            self.assertEqual([(r["outcome"], r["request"], r["note"])
                              for r in cap.records(conn, "px")], [("done", "sort", "all of it")])
        self.assertEqual(self.uses(self.server_conn()), [("r [desktop]", False)])

    def start_and_report(self, alive_for):
        from fornixdb import registry_run as rr
        rr.starting(self.lap.conn, "tx", by="keeper", here="laptop")
        cap.beat(self.lap.conn, {"computer": "laptop", "folder": "/work/tx"}, "s1")
        st = cap.get(self.lap.conn, "tx")["state"]
        cap.end(self.lap.conn, "s1", now=st["started_at"] + alive_for)
        self.fresh(self.lap)
        self.fresh(self.desk)

    def test_runs_travel_in_the_state_report_and_give_up_reads_the_same_everywhere(self):
        from fornixdb import registry_run as rr
        self.start_and_report(60)
        rows = self.server_conn().execute("SELECT computer, what, by FROM reg_remote_run"
                                          ).fetchall()
        self.assertEqual([tuple(r) for r in rows], [("laptop", "starting", "keeper")])
        for conn, here in ((self.lap.conn, "laptop"), (self.desk.conn, "desktop"),
                           (self.server_conn(), cap.HOSTED)):
            v = rr.View(conn, here)
            self.assertEqual(rr.status(v, v.by_name["tx"])["kind"], "gave-up", here)
        # the owner's list on another computer says so too
        self.assertTrue(any(x.startswith("tx on laptop gave up")
                            for x in rr.owner_lines(rr.View(self.desk.conn, "desktop"))))

    def test_a_run_about_another_computers_member_is_a_conflict(self):
        uid = cap.get(self.server_conn(), "tx")["uid"]
        rs.server_change(self.server_conn(), {"op": "state", "computer": "desktop",
                                              "rows": [], "runs": [
                                                  {"uid": uid, "what": "starting", "by": "x",
                                                   "at": time.time()}]},
                         by="s", computer="desktop", op_id=uuid.uuid4().hex)
        self.assertEqual(self.server_conn().execute(
            "SELECT COUNT(*) FROM reg_remote_run").fetchone()[0], 0)
        self.assertEqual([r[0] for r in self.server_conn().execute(
            "SELECT kind FROM reg_conflict")], ["state"])

    def test_an_older_client_report_keeps_the_runs(self):
        self.start_and_report(3600)
        uid = cap.get(self.server_conn(), "tx")["uid"]
        rs.server_change(self.server_conn(), {"op": "state", "computer": "laptop",
                                              "rows": []},
                         by="s", computer="laptop", op_id=uuid.uuid4().hex)
        n = self.server_conn().execute("SELECT COUNT(*) FROM reg_remote_run WHERE uid = ?",
                                       (uid,)).fetchone()[0]
        self.assertEqual(n, 1)

    def test_an_older_servers_snapshot_still_reads(self):
        snap = rs.snapshot(self.server_conn())
        snap.pop("remote_runs")
        snap["tables"].pop("reg_use")
        for t in snap["tables"].values():         # and no loop 2 columns
            if "keeper" in t["cols"]:
                drop = [i for i, c in enumerate(t["cols"])
                        if c in ("keeper", "held_by", "held_at", "held_why", "lifts")]
                t["cols"] = [c for i, c in enumerate(t["cols"]) if i not in drop]
                t["rows"] = [[v for i, v in enumerate(r) if i not in drop] for r in t["rows"]]
        rs.replace_mirror(self.desk.conn, snap, "desktop")
        p = cap.get(self.desk.conn, "tx")
        self.assertEqual((p["keeper"], p["lifts"]), (0, 0))

    def test_wanted_for_another_computer(self):
        from fornixdb import registry_run as rr
        cap.beat(self.lap.conn, {"computer": "laptop", "folder": "/elsewhere"}, "s0")
        self.fresh(self.lap)
        self.fresh(self.desk)
        res = rr.wanted(self.desk.conn, "desktop", "laptop")
        self.assertEqual([i["name"] for i in res["start"]], ["tx"])

    def test_a_use_never_makes_a_waited_stop_too_old(self):
        srv = self.server_conn()
        with srv:                           # listed and admitted an hour ago
            srv.execute("UPDATE reg_made SET made_at = made_at - 3600")
        self.web({"op": "use", "name": "tx", "why": "x"})
        self.web({"op": "record", "name": "tx", "outcome": "done", "request": "a job"})
        rs.server_change(self.server_conn(), {"op": "hold", "name": "tx", "why": "moving"},
                         by="owner", computer="desktop", op_id=uuid.uuid4().hex, age=600)
        self.assertEqual(cap.get(self.server_conn(), "tx")["held_why"], "moving")

    def test_a_reported_row_loses_an_ip_address_or_a_credential_not_its_place(self):
        uid = cap.get(self.server_conn(), "tx")["uid"]
        key = "sk-ant-" + "api03-" + "A1b2C3d4" * 6     # a made-up credential
        now = time.time()
        rs.server_change(self.server_conn(), {
            "op": "state", "computer": "laptop", "rows": [], "runs": [
                {"uid": uid, "what": "starting", "by": "keeper 10.0.0.7", "at": now - 9,
                 "for_whom": "always"},
                {"uid": uid, "what": "not-now", "by": "keeper", "at": now,
                 "why": "busy, see 192.168.1.20"},
                {"uid": uid, "what": "not-now", "by": "keeper", "at": now, "why": key}]},
            by="s", computer="laptop", op_id=uuid.uuid4().hex)
        rows = [tuple(r) for r in self.server_conn().execute(
            "SELECT what, by, for_whom, why FROM reg_remote_run ORDER BY id")]
        self.assertEqual(rows, [("starting", None, "always", None),
                                ("not-now", "keeper", None, None),
                                ("not-now", "keeper", None, None)])

    def test_a_hosted_logins_request_reads_as_one_on_the_keepers_computer(self):
        from fornixdb import registry_run as rr
        self.web({"op": "use", "name": "px", "why": "need photos"}, by="my chat")
        # a computer's own change can't claim it, nor a login drop it
        self.ch(self.desk, {"op": "use", "name": "px", "hosted": True}, by="r")
        self.fresh(self.lap)
        got = [i for i in rr.wanted(self.lap.conn, "laptop")["start"] if i["name"] == "px"]
        self.assertIn("my chat (a hosted login), r [desktop]", got[0]["clause"])
        self.assertIn('"need photos"', got[0]["clause"])

    def test_a_logins_release_leaves_a_computers_use_of_the_same_name(self):
        self.ch(self.desk, {"op": "use", "name": "px"}, by="web")
        self.web({"op": "use", "name": "px"})
        self.assertTrue(self.web({"op": "release", "name": "px"})["ended"])
        self.assertEqual(self.uses(self.server_conn()), [("web [desktop]", True), ("web", False)])
        self.assertFalse(self.web({"op": "release", "name": "px"})["ended"])

    def test_a_release_on_a_copy_leaves_another_computers_use(self):
        for st in (self.desk, self.lap):
            self.ch(st, {"op": "use", "name": "px"}, by="r")
        self.fresh(self.lap)
        with self.offline():
            self.ch(self.lap, {"op": "release", "name": "px"}, by="r")
        self.assertEqual(self.uses(self.lap.conn), [("r [desktop]", True), ("r [laptop]", False)])

    def test_a_second_stop_elsewhere_shows_the_first(self):
        self.ch(self.lap, {"op": "hold", "name": "tx", "why": "moving"}, by="owner")
        p, note = self.ch(self.desk, {"op": "hold", "name": "tx", "why": "mine"}, by="agent")
        self.assertIsNone(note)
        self.assertTrue(p["already"])
        self.assertEqual((p["held_by"], p["held_why"]), ("owner [laptop]", "moving"))
        self.assertEqual(cap.get(self.desk.conn, "tx")["held_why"], "moving")

    def test_times_are_moved_to_this_computers_clock(self):
        self.ch(self.lap, {"op": "use", "name": "px"}, by="r")
        self.ch(self.lap, {"op": "hold", "name": "tx"}, by="owner")
        self.start_and_report_px()
        snap = rs.snapshot(self.server_conn())
        before = {k: self.desk_time(k, snap) for k in ("use", "held", "run")}
        snap["now"] -= 300                  # the server's clock is five minutes behind
        after = {k: self.desk_time(k, snap) for k in ("use", "held", "run")}
        for k in before:
            self.assertAlmostEqual(after[k] - before[k], 300, delta=5, msg=k)

    def start_and_report_px(self):
        from fornixdb import registry_run as rr
        rr.starting(self.lap.conn, "px", by="keeper", here="laptop")
        self.fresh(self.lap)

    def desk_time(self, what, snap):
        rs.replace_mirror(self.desk.conn, snap, "desktop")
        return self.desk.conn.execute({
            "use": "SELECT renewed FROM reg_use", "run": "SELECT at FROM reg_remote_run",
            "held": "SELECT held_at FROM reg_provider WHERE name = 'tx'"}[what]).fetchone()[0]

    def test_a_logins_start_line_or_keeper_waits_for_the_owner(self):
        for f in ({"start_how": "other"}, {"keeper": "yes"}, {"run": "always"}):
            self.assertTrue(self.web({"op": "set", "name": "px", "fields": f}).get("pending"))
        p = cap.get(self.server_conn(), "px")
        self.assertEqual((p["start_how"], p["keeper"], p["run"]), ("px --serve", 0, "on-demand"))

    def test_a_member_that_arrives_as_a_proposal_keeps_nothing(self):
        # a second computer moves up with its own keeper
        srv = self.server_conn()
        with srv:
            srv.execute("INSERT INTO reg_moved(computer, at) VALUES ('laptop', 1.0)")
        tables = {t: rs._rows(self.lap.conn, t) for t in rs.MIRRORED}
        t = tables["reg_provider"]
        i = {c: n for n, c in enumerate(t["cols"])}
        row = list(t["rows"][0])
        for k, v in (("name", "far"), ("uid", "c" * 32), ("super", "far"), ("keeper", 1),
                     ("lifts", 4), ("held_at", 5.0), ("held_by", "x"), ("status", "confirmed"),
                     ("location", '[{"kind": "computer", "value": "desktop"}]')):
            row[i[k]] = v
        t["rows"] = [row]
        rs.server_change(self.server_conn(), {"op": "adopt", "computer": "desktop",
                                              "tables": tables},
                         by="s", computer="desktop", op_id=uuid.uuid4().hex)
        p = cap.get(self.server_conn(), "far")
        self.assertEqual((p["status"], p["keeper"], p["lifts"], p["held_at"], p["held_by"]),
                         ("proposed", 0, 0, None, None))

    def test_the_owner_lifts_on_a_terminal_through_the_server(self):
        import io
        from fornixdb.cli import main as cli_main
        self.ch(self.desk, {"op": "hold", "name": "tx", "why": "moving"}, by="agent")
        self.fresh(self.lap)
        out, stdin = io.StringIO(), io.StringIO("")
        stdin.isatty = out.isatty = lambda: True
        with mock.patch("sys.stdin", stdin), mock.patch("sys.stdout", out), \
                mock.patch("builtins.input", return_value="yes"):
            rc = cli_main(["--db", str(self.lap._db_path), "--no-shared", "registry", "start",
                           "tx"])
        self.assertEqual(rc, 0, out.getvalue())
        srv = self.server_conn()
        self.assertEqual((cap.get(srv, "tx")["held_at"], cap.get(srv, "tx")["lifts"]), (None, 1))
        self.assertEqual(srv.execute("SELECT by FROM reg_event WHERE what = 'lifted'"
                                     ).fetchone()[0], "owner, on laptop")
        self.assertEqual(self.uses(srv), [("owner [laptop]", True)])

    def test_mcp_learns_of_a_stop_made_elsewhere_before_it_starts(self):
        from fornixdb.adapters.mcp_server import FornixMCP
        self.fresh(self.lap)
        self.ch(self.desk, {"op": "hold", "name": "tx", "why": "moving"}, by="owner")
        m = FornixMCP(db_path=self.lap._db_path, shared=False)
        try:                        # closed before tearDown deletes the folder (Windows)
            with mock.patch.object(rs, "FRESH", -1):
                said = m.update_provider("tx", "starting")
        finally:
            m.store.close()
        self.assertIn("stopped on purpose by owner", said)
        self.assertEqual(self.lap.conn.execute("SELECT COUNT(*) FROM reg_run").fetchone()[0], 0)

    # ---- a release with its outcome

    def no_records(self):
        """A server that refuses every record, and nothing else."""
        real = rs._server_apply

        def refuse(conn, c, op, **kw):
            if op == "record":
                raise rs.Refused("not today", 409)
            return real(conn, c, op, **kw)
        return mock.patch.object(rs, "_server_apply", refuse)

    def let_go(self, st, **kw):
        from fornixdb import registry_run as rr
        return rr.let_go(st.conn, lambda c: self.ch(st, c, by="r"), "px", by="r", by_uid=None,
                         here=self.here(st), outcome="done", **kw)

    def test_a_refused_outcome_leaves_the_use_in_place(self):
        self.ch(self.desk, {"op": "use", "name": "px", "why": "sort"}, by="r")
        with self.no_records():
            ok, lines, _ = self.let_go(self.desk)
        self.assertFalse(ok)
        self.assertIn("px was not released", lines[0])
        self.assertEqual([u[1] for u in self.uses(self.server_conn())], [True])
        for conn in (self.server_conn(), self.desk.conn):
            self.assertEqual(cap.records(conn, "px"), [])

    def test_a_server_back_between_the_two_is_not_answered_recorded(self):
        self.ch(self.desk, {"op": "use", "name": "px", "why": "sort"}, by="r")
        real, calls = rs.change, []

        def first_offline(*a, **kw):
            calls.append(1)
            if len(calls) == 1:
                with self.offline():
                    return real(*a, **kw)
            return real(*a, **kw)
        with self.no_records(), mock.patch.object(rs, "change", first_offline):
            ok, lines, _ = self.let_go(self.desk)
        text = "\n".join(lines)
        self.assertTrue(ok)
        self.assertNotIn("; recorded", text)
        self.assertIn("the outcome was not recorded", text)
        self.assertIn("not today", text)

    def test_offline_the_outcome_waits_and_arrives(self):
        self.ch(self.desk, {"op": "use", "name": "px", "why": "sort"}, by="r")
        with self.offline():
            ok, lines, note = self.let_go(self.desk)
        self.assertIn("recorded: done", lines[0])
        self.assertIn("kept on this computer", note)
        self.fresh(self.desk)
        self.assertEqual([r["request"] for r in cap.records(self.server_conn(), "px")], ["sort"])

    def test_an_ip_address_is_refused_where_it_is_written(self):
        for c in ({"op": "record", "outcome": "done", "request": "ssh 10.0.0.5"},
                  {"op": "record", "outcome": "done", "request": "x", "note": "at 10.0.0.5"},
                  {"op": "use", "why": "reach 10.0.0.5"}, {"op": "hold", "why": "10.0.0.5"}):
            with self.assertRaises(cap.RegistryError) as e:
                self.ch(self.desk, {**c, "name": "px"})
            self.assertIn("v1.2.3.4", str(e.exception))
        self.assertEqual(cap.records(self.desk.conn, "px"), [])
        self.ch(self.desk, {"op": "record", "name": "px", "outcome": "done",
                            "request": "check v1.26.0.1"})
        self.assertEqual(len(cap.records(self.server_conn(), "px")), 1)

    def test_a_refused_record_is_not_answered_recorded(self):
        import contextlib
        import io
        from fornixdb.adapters.mcp_server import FornixMCP
        from fornixdb.cli import main as cli_main
        self.fresh(self.lap)
        out, err = io.StringIO(), io.StringIO()
        with self.no_records():
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli_main(["--db", str(self.lap._db_path), "--no-shared", "registry",
                               "record", "px", "sort", "--outcome", "done"])
            self.assertEqual((rc, out.getvalue()), (1, ""))
            self.assertIn("not kept: the server refused it: not today", err.getvalue())
            m = FornixMCP(db_path=self.lap._db_path, shared=False)
            try:
                said = m.update_provider("px", "record", outcome="done", request="sort")
            finally:
                m.store.close()
        self.assertIn("not recorded", said)
        self.assertNotIn("recorded for", said)

    # ---- goals

    def test_a_goal_made_on_one_computer_is_seen_on_every_one(self):
        from fornixdb import registry_goal as rg
        g, note = self.ch(self.desk, {"op": "goal", "goal": "weekly report"}, by="r")
        self.assertIsNone(note)
        with self.offline():
            self.ch(self.desk, {"op": "record", "name": "px", "outcome": "done",
                                "request": "sort", "goal": g["uid"]}, by="r")
            self.ch(self.desk, {"op": "verdict", "uid": g["uid"], "result": "done"}, by="r")
        self.fresh(self.desk)
        self.fresh(self.lap)
        for conn in (self.server_conn(), self.desk.conn, self.lap.conn):
            got = rg.get(conn, g["uid"])
            self.assertEqual(rg.result(got), "done")
            self.assertTrue(got["closed"])
            self.assertEqual([p["name"] for p in rg.parts(conn, g["uid"])], ["px"])
        # another computer's session of the same name is not the arranger
        self.ch(self.lap, {"op": "verdict", "uid": g["uid"], "result": "failed"}, by="r")
        self.assertEqual(rg.result(rg.get(self.server_conn(), g["uid"])), "disputed")

    def test_a_fetched_goal_is_still_the_arrangers(self):
        from fornixdb import registry_goal as rg
        g, _ = self.ch(self.desk, {"op": "goal", "goal": "weekly report"}, by="r")
        self.fresh(self.desk)                   # now "r [desktop]"
        self.fresh(self.lap)
        self.assertEqual(rg.mine(self.desk.conn, by="r", here="desktop")["uid"], g["uid"])
        self.assertIsNone(rg.mine(self.lap.conn, by="r", here="laptop"))

    def test_goal_times_are_on_the_readers_clock(self):
        from fornixdb import registry_goal as rg
        g, _ = self.ch(self.desk, {"op": "goal", "goal": "weekly report"}, by="r")
        self.ch(self.desk, {"op": "verdict", "uid": g["uid"], "result": "done"}, by="r")
        snap = rs.snapshot(self.server_conn())
        snap["now"] -= 5000                     # a server 5000 s behind this computer
        cols, row = (snap["tables"]["reg_goal"][k] for k in ("cols", "rows"))
        was = dict(zip(cols, row[0]))
        rs.replace_mirror(self.lap.conn, snap, "laptop")
        for k in ("began", "touched", "closed"):
            self.assertAlmostEqual(rg.get(self.lap.conn, g["uid"])[k], was[k] + 5000, delta=60)

    def test_a_hosted_login_opens_a_goal_and_is_never_the_owner(self):
        from fornixdb import registry_goal as rg
        out = self.web({"op": "goal", "goal": "plan", "by_uid": "f" * 32})
        g = rg.get(self.server_conn(), out["uid"])
        self.assertEqual((g["by_uid"], g["hosted"]), (None, 1))
        self.web({"op": "verdict", "uid": g["uid"], "result": "done"})
        text = "\n".join(rg.case_lines(self.server_conn(), rg.get(self.server_conn(), g["uid"])))
        self.assertEqual(text.count("(a hosted login)"), 2)
        with self.assertRaises(rs.Refused) as e:
            self.web({"op": "owner_verdict", "uid": g["uid"], "result": "wrong"})
        self.assertEqual(e.exception.status, 403)
        self.fresh(self.lap)
        self.ch(self.lap, {"op": "owner_verdict", "uid": g["uid"], "result": "wrong"}, by="owner")
        self.assertEqual(rg.result(rg.get(self.server_conn(), g["uid"])), "wrong")

    def case(self, st=None, **kw):
        g, _ = self.ch(st or self.desk, {"op": "goal", "goal": "weekly report", "result": "done",
                                         "with": [["px", "draw charts"]], **kw}, by="r")
        return g

    def test_nobody_files_a_part_under_anothers_goal(self):
        from fornixdb import registry_goal as rg
        g = self.case()
        for op in ({"op": "record", "outcome": "wrong", "request": "anything"},
                   {"op": "use", "why": "anything"}):
            self.web({**op, "name": "px", "goal": g["uid"]})
            self.ch(self.lap, {**op, "name": "px", "goal": g["uid"]}, by="r")
        srv = self.server_conn()
        self.assertEqual([p["request"] for p in rg.parts(srv, g["uid"])], ["draw charts"])
        self.assertEqual(rg.using(srv, g["uid"]), [])
        self.assertEqual(len(cap.records(srv, "px")), 3)       # each kept, as a plain record
        # its arranger's late word still belongs to it
        self.ch(self.desk, {"op": "record", "name": "px", "outcome": "failed",
                            "request": "draw charts", "goal": g["uid"]}, by="r")
        self.assertEqual([p["outcome"] for p in rg.parts(srv, g["uid"])], ["failed"])

    def test_a_members_goal_takes_its_parts_from_a_new_session(self):
        from fornixdb import registry_goal as rg
        uid = cap.get(self.server_conn(), "px")["uid"]
        g, _ = self.ch(self.desk, {"op": "goal", "goal": "weekly", "by_uid": uid}, by="s1")
        self.ch(self.desk, {"op": "record", "name": "px", "outcome": "done", "request": "sort",
                            "goal": g["uid"], "by_uid": uid}, by="s2")
        self.assertEqual(len(rg.parts(self.server_conn(), g["uid"])), 1)

    def test_a_login_cannot_lock_a_goal(self):
        from fornixdb import registry_goal as rg
        g, _ = self.ch(self.desk, {"op": "goal", "goal": "weekly report"}, by="r")
        for n in range(8):
            try:
                self.web({"op": "verdict", "uid": g["uid"], "result": "wrong", "note": str(n)})
            except rs.Refused:
                pass
        _, note = self.ch(self.desk, {"op": "verdict", "uid": g["uid"], "result": "done"}, by="r")
        self.assertIsNone(note)
        self.assertTrue(rg.get(self.server_conn(), g["uid"])["closed"])

    def test_the_owner_closes_the_owners_goal_on_every_copy(self):
        from fornixdb import registry_goal as rg
        g, _ = self.ch(self.lap, {"op": "goal", "goal": "weekly report"}, by="owner")
        self.ch(self.lap, {"op": "owner_verdict", "uid": g["uid"], "result": "done"}, by="owner")
        for conn in (self.server_conn(), self.lap.conn):
            self.assertTrue(rg.get(conn, g["uid"])["closed"])
        self.fresh(self.lap)
        got = rg.get(self.lap.conn, g["uid"])
        self.assertTrue(got["closed"])
        self.assertEqual([(v["by"], v["owner"], v["arranger"]) for v in got["verdicts"]],
                         [("owner, on laptop", True, True)])

    def test_a_fetched_goal_is_closed_by_its_arranger(self):
        from fornixdb import registry_goal as rg
        g, _ = self.ch(self.desk, {"op": "goal", "goal": "weekly report"}, by="r")
        self.fresh(self.desk)                   # its writer reads "r [desktop]" now
        with self.offline():
            got, _ = self.ch(self.desk, {"op": "verdict", "uid": g["uid"], "result": "done"},
                             by="r")
        self.assertTrue(got["closed"])
        self.assertTrue(got["verdicts"][0]["arranger"])

    def test_a_goal_made_offline_keeps_its_date(self):
        from fornixdb import registry_goal as rg
        with self.offline():
            g, _ = self.ch(self.desk, {"op": "goal", "goal": "weekly report"}, by="r")
            self.ch(self.desk, {"op": "verdict", "uid": g["uid"], "result": "done"}, by="r")
        with self.desk.conn as c:
            c.execute("UPDATE reg_outbox SET at = at - 345600")
        self.fresh(self.desk)
        got = rg.get(self.server_conn(), g["uid"])
        for t in (got["began"], got["closed"], got["verdicts"][0]["at"]):
            self.assertAlmostEqual(time.time() - t, 345600, delta=120)

    def test_an_older_remove_rule_that_waited_is_refused(self):
        self.ch(self.lap, {"op": "set", "name": "px", "fields": {"rules": ["ask first"]}})
        with self.assertRaises(rs.Refused) as e:
            rs.server_change(self.server_conn(), {"op": "remove_rule", "name": "px",
                                                  "rules": ["ask first"]}, by="owner [desktop]",
                             computer="desktop", op_id="old", age=86400)
        self.assertIn("newer change", str(e.exception))

    def test_a_refused_goal_change_names_the_goal(self):
        text = rs.refused_lines([{"change": {"op": "verdict", "uid": "3f9c1" + "0" * 27},
                                  "why": "no"}])[0]
        self.assertIn("(verdict g3f9c1)", text)

    def test_a_past_goal_is_found_from_another_computer(self):
        g, _ = self.ch(self.desk, {"op": "goal", "goal": "weekly report with charts",
                                   "result": "failed", "with": [["px", "draw charts"]]}, by="r")
        self.assertIsNone(cap.find(self.lap.conn, "weekly report with charts")["cases"])
        self.fresh(self.lap)
        got = cap.find(self.lap.conn, "weekly report with charts")["cases"]
        self.assertEqual([(x["uid"], x["result"]) for x in got["shown"]], [(g["uid"], "failed")])

    def test_a_goal_holds_no_ip_address(self):
        g = self.case()
        one = {"op": "goal", "goal": "x", "result": "done", "with": [["px", None]]}
        said = {"op": "verdict", "uid": g["uid"], "result": "wrong"}
        for c in ({**one, "note": "at 10.0.0.5"}, {**said, "note": "at 10.0.0.5"},
                  {**said, "check": "ping 10.0.0.5"},
                  {**said, "op": "owner_verdict", "note": "at 10.0.0.5"},
                  {**said, "op": "owner_verdict", "check": "ping 10.0.0.5"},
                  {"op": "goal", "goal": "fix 10.0.0.5"},
                  {"op": "goal", "goal": "x", "result": "done", "with": [["px", "at 10.0.0.5"]]},
                  {"op": "goal", "goal": "x", "result": "done", "with": [["px", None]],
                   "check": "ping 10.0.0.5"}):
            with self.assertRaises(cap.RegistryError) as e:
                self.ch(self.desk, c)
            self.assertIn("'10.0.0.5'", str(e.exception))   # the writer learns which words
            with self.assertRaises(rs.Refused) as e:
                rs.server_change(self.server_conn(), c, by="r [desktop]", computer="desktop",
                                 op_id=uuid.uuid4().hex)
            self.assertIn("no IP addresses", str(e.exception))
            self.assertNotIn("10.0.0.5", str(e.exception))

    def test_a_goal_never_makes_a_waited_stop_late(self):
        with self.offline():
            self.ch(self.desk, {"op": "hold", "name": "px", "why": "moving"}, by="r")
        g, _ = self.ch(self.lap, {"op": "goal", "goal": "report", "result": "done",
                                  "with": [["px", "sort"]]}, by="q")
        self.fresh(self.desk)
        self.assertTrue(cap.get(self.server_conn(), "px")["held_at"])

    def test_an_older_server_refuses_a_goal_and_the_copy_is_put_back(self):
        from fornixdb import registry_goal as rg
        with mock.patch.object(rs, "OPS", tuple(o for o in rs.OPS if o != "goal")):
            _, note = self.ch(self.desk, {"op": "goal", "goal": "weekly report"}, by="r")
        self.assertIn("needs a newer FornixDB", note)
        self.assertEqual(rg.latest(self.desk.conn), [])
