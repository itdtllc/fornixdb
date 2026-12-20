"""The capability registry seen from every computer (loop 1 step B): two
computers and a server over HTTP, as the shared-task tests do."""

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
            self.assertIn("registry changes", said)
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

    def test_first_computer_moves_up_as_it_is_then_others_offer_proposals(self):
        lap = self.machine("laptop")
        self.sync("laptop")
        cap.add(lap.conn, "tx", purpose="turns speech into text", location=place("laptop"))
        cap.confirm(lap.conn, "tx", by="owner", add=["never deletes files"])
        cap.add(lap.conn, "notes", purpose="takes notes", location=place("laptop", "/n"))
        here = cap.this_computer(lap.conn)
        self.assertIsNone(rs.refresh(lap.conn, sy.load(lap._db_path), here=here, force=True))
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
        self.assertIsNone(rs.refresh(lap.conn, sy.load(lap._db_path), here=here, force=True))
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
        self.assertIsNone(rs.refresh(lap.conn, sy.load(lap._db_path), here=here, force=True))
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
        self.assertIsNone(rs.refresh(lap.conn, sy.load(lap._db_path), here=here, force=True))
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
        self.assertIsNone(rs.refresh(lap.conn, cfg, here=here, force=True))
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
        self.assertIsNone(rs.refresh(lap.conn, sy.load(lap._db_path), here=here, force=True))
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
