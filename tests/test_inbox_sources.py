"""What may reach another computer's inbox, end to end over real HTTP: notes
from a connected assistant do; another computer's text does not, whichever
route it takes. Then the two ways to tell assistants apart that share one
login: computers report their own saves, and the owner introduces a sender."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import contextlib
import io
import json
import os
import sqlite3
import sys
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import auth as au
from fornixdb import sync as sy
from fornixdb.adapters import claude_code_report as rep
from fornixdb.cli import main as cli_main
from fornixdb.origin import fingerprint
from test_sync import SyncCase, gists

BOTH = ["for-laptop", "for-desktop"]


class SourceCase(SyncCase):
    MODE = "push"

    def setUp(self):
        super().setUp()
        self.lap, self.desk = self.machine("laptop"), self.machine("desktop")
        self.sync("laptop")
        self.sync("desktop")

    def sid(self, gist):
        with self.server() as s:
            return s.conn.execute("SELECT id FROM memory WHERE gist = ?", (gist,)).fetchone()[0]

    def replace(self, old, new):
        """On the server, whoever wrote them: `new` supersedes `old`."""
        with self.server() as s:
            s.supersede(self.sid(old), self.sid(new))

    def from_desk(self, gist, **kw):
        self.desk.store(gist, **kw)
        self.sync("desktop")

    def live(self, st=None):
        return sorted(r[0] for r in (st or self.lap).conn.execute(
            "SELECT gist FROM memory WHERE superseded_time IS NULL"))

    def token(self, name):
        return sy.load(self.stores[name]._db_path)["token"]

    def post(self, path, body, token):
        r = urllib.request.Request(self.url + path, data=json.dumps(body).encode(), headers={
            "Authorization": "Bearer " + token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r) as f:
                return f.status, json.loads(f.read() or b"{}"), dict(f.headers)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}"), {}


class TestRoutes(SourceCase):
    """The routes another computer's text took into an inbox up to 1.16.0."""

    def test_a_connector_note_arrives(self):
        self.said("hello", ["for-laptop"])
        self.sync("laptop")
        self.assertEqual(gists(self.lap), ["hello"])

    def test_uploaded_with_the_topic(self):
        self.from_desk("desk", topics=["for-laptop"])
        self.sync("laptop")
        self.assertEqual(gists(self.lap), [])

    def test_uploaded_and_calling_itself_a_connector_note(self):
        self.from_desk("desk", topics=["for-laptop"], source="mcp-http", writer="Web Assistant")
        self.sync("laptop")
        self.assertEqual(gists(self.lap), [])

    def test_a_computers_token_used_as_an_assistant(self):
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "remember", "arguments": {"title": "t", "content": "desk",
                                              "topics": ["for-laptop"]}}}
        st, out, _ = self.post("/mcp", call, self.token("desktop"))
        self.assertEqual(st, 200)
        self.assertIn("NOT delivered to laptop: this connection uses a computer's token",
                      out["result"]["content"][0]["text"])
        self.sync("laptop")
        self.assertEqual(gists(self.lap), [])

    def test_the_hosted_command_line(self):
        st, out, _ = self.post("/cli", {"argv": [
            "store", "--gist", "desk", "--topic", "for-laptop", "--source", "mcp-http"]},
            self.token("desktop"))
        self.assertEqual((st, out["rc"]), (200, 0), out)
        self.sync("laptop")
        self.assertEqual(gists(self.lap), [])

    def test_a_delivered_note_replaced_by_another_computer(self):
        self.said("note", ["for-laptop"])
        self.sync("laptop")
        self.from_desk("desk")
        self.replace("note", "desk")
        self.sync("laptop")
        self.assertEqual((gists(self.lap), self.live()), (["note"], ["note"]))

    def test_its_own_memory_replaced_by_another_computer(self):
        self.lap.store("mine")
        self.sync("laptop")
        self.from_desk("desk")
        self.replace("mine", "desk")
        self.sync("laptop")
        self.assertEqual((gists(self.lap), self.live()), (["mine"], ["mine"]))

    def test_a_shared_note_replaced_on_the_other_computer(self):
        self.said("for both", BOTH)
        self.sync("laptop")
        self.sync("desktop")
        old = self.desk.conn.execute("SELECT id FROM memory").fetchone()[0]
        self.desk.supersede(old, self.desk.store("desk rewrote it"))
        self.sync("desktop")
        self.sync("laptop")
        self.assertEqual(self.live(), ["for both"])
        self.assertEqual(gists(self.lap), ["for both"])


class TestReplacements(SourceCase):
    def newer(self):
        return sorted(r["gist"] for r in self.lap.timeline("2000", "2100")
                      if r.get("newer_on_server"))

    def test_the_mark_comes_and_goes(self):
        mid = self.lap.store("the port is 80")
        self.sync("laptop")
        self.from_desk("desk says 81")
        self.replace("the port is 80", "desk says 81")
        self.sync("laptop")
        self.assertEqual(self.newer(), ["the port is 80"])
        self.assertTrue(self.lap.show(mid)["newer_on_server"])
        self.assertTrue(self.lap.recall("port")[0]["newer_on_server"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli_main(["--db", self.lap._db_path, "--no-shared", "recall", "port"])
        self.assertIn("newer version is on the server", out.getvalue())
        # nothing is sent back up because of it
        self.assertEqual(sy.status(self.lap.conn, self.lap._db_path)["pending"], 0)
        # the assistant settles it: the other computer's step is skipped
        self.said("it is 443")
        self.replace("desk says 81", "it is 443")
        self.sync("laptop")
        self.assertEqual(self.live(), ["it is 443"])
        self.assertEqual(gists(self.lap), ["it is 443", "the port is 80"])
        self.assertEqual(self.newer(), [])

    def test_all_at_once_the_middle_step_is_skipped(self):
        self.said("v1", ["for-laptop"])
        self.sync("laptop")
        self.from_desk("desk v2")
        self.said("v3")
        self.replace("v1", "desk v2")
        self.replace("desk v2", "v3")
        self.sync("laptop")
        self.assertEqual((gists(self.lap), self.live()), (["v1", "v3"], ["v3"]))

    def test_forgotten_after_a_replacement_it_may_not_have(self):
        self.lap.store("mine")
        self.sync("laptop")
        self.from_desk("desk")
        self.replace("mine", "desk")
        self.sync("laptop")
        with self.server() as s:
            s.tombstone(self.sid("desk"))
        self.sync("laptop")
        self.assertEqual((gists(self.lap), self.live()), (["mine"], []))

    def test_an_undelivered_note_already_replaced_still_arrives_marked(self):
        self.said("note", ["for-laptop"])
        self.from_desk("desk")
        self.replace("note", "desk")
        self.assertEqual(self.sync("laptop")["delivered"], 1)
        self.assertEqual((self.live(), self.newer()), (["note"], ["note"]))

    def test_a_delivered_note_sent_back_up_keeps_its_origin(self):
        self.said("for both", BOTH)
        self.sync("desktop")
        self.desk.tag(1, "seen")
        self.sync("desktop")
        self.sync("laptop")
        self.assertEqual(gists(self.lap), ["for both"])
        self.assertEqual([r[0] for r in self.lap.conn.execute("SELECT name FROM topic")],
                         ["for-desktop", "for-laptop"])          # not the other's "seen"

    def test_the_text_was_changed_on_the_way(self):
        mid = self.said("as written", ["for-laptop"])
        with self.server() as s:
            s.set_gist(mid, "as changed")
        self.sync("laptop")
        self.assertEqual(gists(self.lap), [])

    def test_no_queries_of_others_come_along(self):
        self.lap.store("mine")
        self.sync("laptop")
        with self.server() as s:
            s.mark_irrelevant(self.sid("mine"), "a private question")
        self.said("better")
        self.replace("mine", "better")
        self.sync("laptop")
        self.assertEqual(self.live(), ["better"])
        self.assertEqual(self.lap.conn.execute("SELECT COUNT(*) FROM recall_feedback")
                         .fetchone()[0], 0)

    def test_a_page_cannot_pass_a_row_off_as_this_computers_own(self):
        """A chain through a row said to be 'own' that was never here."""
        self.lap.store("mine")
        self.sync("laptop")
        from fornixdb.merge import store_uuid
        self.from_desk("desk")
        self.replace("mine", "desk")
        with self.server() as s:
            uid, page = store_uuid(s.conn), self.d / "page.db"
            me = store_uuid(self.lap.conn)
            sy.build_delta(s.conn, [self.sid("mine"), self.sid("desk")], page, closed=True,
                           origins={self.sid("mine"): (me, 1), self.sid("desk"): (me, 999)})
        d = sqlite3.connect(page)
        d.executescript("CREATE TABLE sync_verdict (memory_id, why);"
                        "INSERT INTO sync_verdict SELECT id, 'own' FROM memory;"
                        "CREATE TABLE sync_newer (memory_id);")
        d.close()
        sy.apply_corrections(self.lap.conn, page, uid, label="server")
        self.assertEqual((gists(self.lap), self.live()), (["mine"], ["mine"]))

    def test_an_older_server_then_an_upgrade(self):
        real = self.hub.sync_info
        self.hub.sync_info = lambda *a: {**real(), "journal": None,
                                        "features": ["corrections", "inbox", "forgets"]}
        page = self.hub.sync_page

        def old_page(*a, **k):
            data, out = page(*a, **k)
            p = self.d / "old.db"
            p.write_bytes(data)
            with contextlib.closing(sqlite3.connect(p)) as d, d:
                d.execute("DROP TABLE sync_verdict")
                d.execute("DROP TABLE sync_newer")
            return p.read_bytes(), out
        self.hub.sync_page = old_page
        self.said("hello", ["for-laptop"])
        self.assertTrue(self.sync("laptop")["old_origins"])
        self.assertTrue(sy.status(self.lap.conn, self.lap._db_path)["old_origins"])
        self.assertEqual(gists(self.lap), [])
        self.hub.sync_info, self.hub.sync_page = real, page
        self.assertFalse(self.sync("laptop")["old_origins"])
        self.assertEqual(gists(self.lap), ["hello"])
        self.assertFalse(sy.status(self.lap.conn, self.lap._db_path)["old_origins"])


class ConnectorCase(SourceCase):
    """Calls over HTTP with a real connector token, as a web client makes them."""

    def setUp(self):
        super().setUp()
        c = self.auth.register({"client_name": "Claude", "redirect_uris": [
            "http://127.0.0.1:1/cb"]})
        with self.auth.conn as db:
            db.execute("UPDATE client SET approved = 1, display_name = 'FornixDB' "
                       "WHERE client_id = ?", (c["client_id"],))
        self.cid = c["client_id"]
        self.web_token = self.auth._issue(self.cid, "g", "memory.read memory.write")[
            "access_token"]

    def call(self, tool, token=None, **args):
        st, out, _ = self.post("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": {"name": tool, "arguments": args}},
                               token or self.web_token)
        self.assertEqual(st, 200, out)
        return out["result"]["content"][0]["text"]

    def hook(self, name, tool, args, session="s-1"):
        """The report hook as Claude Code runs it on computer `name`."""
        payload = {"hook_event_name": "PreToolUse", "session_id": session,
                   "tool_name": f"mcp__claude_ai_Memory__{tool}", "tool_input": args}
        stdin = mock.Mock(buffer=io.BytesIO(json.dumps(payload).encode()))
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", stdin), contextlib.redirect_stdout(out):
            self.assertEqual(rep.main(["--db", self.stores[name]._db_path]), 0)
        self.assertEqual(out.getvalue(), "")

    def origin(self):
        with self.server() as s:
            s.conn.row_factory = sqlite3.Row
            return dict(s.conn.execute("SELECT * FROM memory_origin ORDER BY memory_id DESC "
                                       "LIMIT 1").fetchone())


class TestReports(ConnectorCase):
    NOTE = {"title": "t", "content": "from a session\n  on the desktop", "topics": BOTH}

    def test_a_reported_save_is_held_and_says_so(self):
        self.hook("desktop", "remember", self.NOTE, session="abc")
        out = self.call("remember", **self.NOTE)
        self.assertIn("NOT delivered to laptop: this was saved by a session on desktop", out)
        self.assertIn("delivers this to desktop", out)       # its own inbox is its own
        o = self.origin()
        self.assertEqual((o["via"], o["claimed_by"], o["claimed_session"], o["hold"]),
                         ("connector", "desktop", "abc", "claimed"))
        self.sync("laptop")
        self.assertEqual(gists(self.lap), [])
        self.assertEqual(self.sync("desktop")["delivered"], 1)
        # one report, one save: the same text from the assistant is delivered
        self.assertIn("delivers this to laptop", self.call("remember", **self.NOTE))

    def test_the_fingerprint_ignores_spacing_and_form_not_words(self):
        a = {"content": "café  au\nlait", "topics": ["x"], "project": None}
        b = {"topics": ["x"], "content": "café au lait", "pass": "p"}
        self.assertEqual(fingerprint("remember", a), fingerprint("remember", b))
        self.assertNotEqual(fingerprint("remember", a),
                            fingerprint("remember", {**a, "content": "café au thé"}))
        self.assertNotEqual(fingerprint("remember", a), fingerprint("remind_me", a))

    def test_batches_and_expiry(self):
        items = {"items": [{"title": "a", "content": "one", "topics": ["for-laptop"]},
                           {"title": "b", "content": "two", "topics": ["for-laptop"]}]}
        self.hook("desktop", "remember_many", items)
        self.assertEqual(self.call("remember_many", **items).count("NOT delivered"), 2)
        self.hook("desktop", "remember", self.NOTE)
        with self.auth.conn as db:
            db.execute("UPDATE claim SET created = created - ?", (au.CLAIM_TTL + 1,))
        self.assertNotIn("NOT delivered", self.call("remember", **self.NOTE))

    def test_only_a_computers_token_can_report(self):
        body = {"fingerprint": fingerprint("remember", self.NOTE)}
        self.assertEqual(self.post("/report", body, self.web_token)[0], 403)
        self.assertEqual(self.post("/report", {"fingerprint": "x"}, self.token("desktop"))[0],
                         400)
        self.assertEqual(self.post("/report", body, self.token("desktop"))[0], 200)

    def test_the_hook_never_gets_in_the_way(self):
        p = {"tool_name": "mcp__fornixdb__remember", "tool_input": {}}
        self.assertEqual(rep.report(p, self.desk._db_path), "not a connector save")
        p["tool_name"] = "mcp__claude_ai_Memory__remember"
        self.assertEqual(rep.report(p, self.d / "elsewhere.db"), "no server")
        self.srv.shutdown()
        self.srv.server_close()
        self.hook("desktop", "remember", self.NOTE)              # no server: still silent


class TestIntroduction(ConnectorCase):
    NOTE = {"title": "t", "content": "a note", "topics": ["for-laptop"]}

    def setUp(self):
        super().setUp()
        self.server_cli("senders", "--introduced-only")

    def test_a_code_being_used_does_not_shut_the_others_out(self):
        self.server_cli("senders", "--accept-any")
        self.introduce()
        self.assertFalse(self.auth.introduced_only())
        self.assertIn("delivers this to laptop", self.call("remember", **self.NOTE))
        self.sync("laptop")
        self.assertEqual(gists(self.lap), ["a note"])

    def introduce(self, name="Web Assistant"):
        out = self.call("introduce", code=self.auth.introduce(name))
        self.assertIn(f"introduced as {name}", out)
        return out.split("Your pass: ")[1].split()[0]

    def test_with_introduced_only_on_the_pass_delivers(self):
        self.server_cli("senders", "--accept-any")
        self.assertIn("delivers this", self.call("remember", **self.NOTE))
        self.server_cli("senders", "--introduced-only")
        pw = self.introduce()
        out = self.call("remember", **{**self.NOTE, "content": "no pass", "title": "n"})
        self.assertIn("NOT delivered to laptop: this server delivers only", out)
        out = self.call("remember", **{**self.NOTE, "content": "with pass", "pass": pw,
                                       "title": "w"})
        self.assertIn("delivers this to laptop", out)
        self.assertEqual(self.origin()["sender"], "Web Assistant")
        self.sync("laptop")
        self.assertEqual(self.live(), ["a note", "with pass"])    # the first was promised
        # the pass is nowhere but hashed
        for p in (self.server_db, self.auth.path, self.hub.log_path, self.lap._db_path):
            for f in p_and_wal(p):
                self.assertNotIn(pw.encode(), f.read_bytes())

    def test_codes_work_once_and_expire(self):
        code = self.auth.introduce("Web Assistant")
        self.assertIn("introduced as", self.call("introduce", code=code.lower()))
        self.assertIn("refused", self.call("introduce", code=code))
        code = self.auth.introduce("Web Assistant")
        with self.auth.conn as db:
            db.execute("UPDATE introduction SET expires = 1 WHERE used IS NULL")
        self.assertIn("refused", self.call("introduce", code=code))

    def test_a_computers_session_cannot_be_introduced(self):
        code = self.auth.introduce("Web Assistant")
        self.hook("desktop", "introduce", {"code": code})
        self.assertIn("refused: a session on desktop", self.call("introduce", code=code))
        self.assertIn("introduced as Web Assistant", self.call("introduce", code=code))
        # nor over its own token
        st, out, _ = self.post("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": {"name": "introduce", "arguments": {
                                            "code": "x"}}}, self.token("desktop"))
        self.assertIn("error", out)

    def test_a_copied_pass_used_by_a_reported_session_is_held_and_counted(self):
        pw = self.introduce()
        note = {**self.NOTE, "pass": pw}
        self.hook("desktop", "remember", note)
        self.assertIn("carries Web Assistant's pass but was saved by a session on desktop",
                      self.call("remember", **note))
        self.assertEqual(self.auth.senders()[0]["conflicts"], 1)
        self.assertIn("WARNING: 1 note(s) held", self.server_cli("senders")[1])
        self.sync("laptop")
        self.assertEqual(gists(self.lap), [])

    def test_a_pass_written_into_a_note_is_refused(self):
        pw = self.introduce()
        for tool, args in (("remember", {"title": "t", "content": f"my pass is {pw}"}),
                           ("recall_memory", {"query": pw}),
                           ("jot", {"note": pw, "pass": pw})):
            self.assertIn("refused: the text contains", self.call(tool, **args))
        with self.server() as s:
            self.assertEqual(gists(s), [])

    def test_lapsed_ended_replaced_or_on_another_login(self):
        pw = self.introduce()
        self.assertIsNone(self.auth.check_pass(pw, "another login"))
        self.assertIsNotNone(self.auth.check_pass(pw, self.cid))
        self.assertIsNotNone(self.auth.check_pass(pw + "\u00a0\n", self.cid))  # pasted so
        self.assertIsNone(self.auth.check_pass(pw + "\ud83d", self.cid))
        with self.auth.conn as db:
            db.execute("UPDATE sender SET last_used = last_used - ?", (au.SENDER_IDLE + 1,))
        out = self.call("remember", **{**self.NOTE, "pass": pw})
        self.assertIn("has to introduce you again", out)      # and still not open to all
        new = self.introduce()
        self.assertEqual([r["state"] for r in self.auth.senders()], ["replaced", "active"])
        # a note still waiting when its sender is ended stays on the server
        self.call("remember", **{**self.NOTE, "content": "waiting", "pass": new})
        self.assertEqual(self.server_cli("senders", "--end", "Web Assistant")[0], 0)
        self.sync("laptop")
        self.assertEqual(gists(self.lap), [])
        self.assertIn("every connected assistant",
                      self.server_cli("senders", "--accept-any")[1])
        self.assertIn("delivers this", self.call("remember", **{**self.NOTE, "content": "x"}))

    def server_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = cli_main(["--db", self.server_db, "server", "--auth-db",
                           str(self.auth.path), *argv])
        return rc, out.getvalue()

    def test_cli(self):
        self.assertIn("nobody is introduced yet",
                      self.server_cli("senders", "--introduced-only")[1])
        self.server_cli("senders", "--accept-any")
        rc, out = self.server_cli("introduce", "Web Assistant")
        self.assertIn("server senders --introduced-only", out)
        code = out.split("code for Web Assistant: ")[1].split()[0]
        self.assertEqual(rc, 0)
        self.assertIn("every connected assistant", self.server_cli("senders")[1])
        self.assertIn("introduced as Web Assistant", self.call("introduce", code=code))
        self.assertIn("every connected assistant", self.server_cli("senders")[1])
        self.assertIn("senders you introduced, only",
                      self.server_cli("senders", "--introduced-only")[1])

    def test_the_tool_is_offered_to_connectors_only(self):
        def tools(token):
            _, out, _ = self.post("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                  token)
            return {t["name"]: t["inputSchema"]["properties"] for t in out["result"]["tools"]}
        web, desk = tools(self.web_token), tools(self.token("desktop"))
        self.assertIn("introduce", web)
        self.assertIn("pass", web["remember"])
        self.assertNotIn("introduce", desk)
        self.assertNotIn("pass", desk["remember"])


class TestAssistantTokens(ConnectorCase):
    """A token the owner made for an AI, not for a computer."""

    def setUp(self):
        super().setUp()
        self.aid, self.atok = self.auth.create_static("Local Model", assistant=True)

    def note(self, text, **kw):
        return self.call("remember", token=self.atok, title="", content=text,
                         topics=["for-laptop"], **kw)

    def test_its_note_arrives_and_only_where_it_is_addressed(self):
        self.assertIn("delivers this to laptop", self.note("from the local model"))
        self.sync("laptop")
        self.sync("desktop")
        self.assertEqual(gists(self.lap), ["from the local model"])
        self.assertEqual(gists(self.desk), [])
        self.assertEqual(self.origin()["via"], "assistant")

    def test_it_needs_no_introduction_when_others_do(self):
        self.auth.redeem(self.auth.introduce("Web Assistant"), self.cid)
        self.auth.set_introduced_only(True)
        self.assertIn("delivers this to laptop", self.note("still delivered"))
        self.assertNotIn("Only notes from senders", self.call("startup_context", self.atok))
        self.assertIn("NOT delivered", self.call("remember", title="", content="no pass",
                                                 topics=["for-laptop"]))
        self.sync("laptop")
        self.assertEqual(gists(self.lap), ["still delivered"])

    def test_a_pass_it_sends_is_not_stored(self):
        self.note("with somebody's pass", **{"pass": au.PASS_PREFIX + "x" * 32})
        with self.server() as s:
            dump = "\n".join(s.conn.iterdump())
        self.assertNotIn(au.PASS_PREFIX, dump)

    def test_a_save_that_a_computer_reports_is_held(self):
        args = {"title": "", "content": "by a session", "topics": ["for-laptop"]}
        self.hook("desktop", "remember", args)
        self.assertIn("NOT delivered to laptop", self.call("remember", self.atok, **args))
        self.sync("laptop")
        self.assertEqual(gists(self.lap), [])

    def test_it_is_no_computer(self):
        for path, body in (("/sync/corrections", {"store": "x", "inbox": None}),
                           ("/sync/pull", {}),
                           ("/report", {"fingerprint": "0" * 64})):
            st, out, _ = self.post(path, body, self.atok)
            self.assertEqual((path, st), (path, 403))
            self.assertIn("assistant's token", out["error"])
        self.assertNotIn("Local Model", [b["name"] for b in self.auth.inboxes()])

    def test_revoking_it_stops_what_was_not_delivered_yet(self):
        self.note("too late")
        self.auth.revoke_client(self.aid)
        self.sync("laptop")
        self.assertEqual(gists(self.lap), [])

    def test_scopes(self):
        for scope in ("memory.read", "memory.read memory.write owner-admin"):
            with self.assertRaises(ValueError):
                self.auth.create_static("Other", scope, assistant=True)

    def test_cli(self):
        out = io.StringIO()
        f = self.d / "agent.token"
        with contextlib.redirect_stdout(out):
            rc = cli_main(["--db", self.server_db, "server", "token", "create", "--name",
                           "Agent", "--assistant", "--out", str(f)])
            cli_main(["--db", self.server_db, "server", "clients"])
            cli_main(["--db", self.server_db, "server", "senders"])
        self.assertEqual(rc, 0)
        self.assertIn("an assistant's token", out.getvalue())
        self.assertIn("with their own token: Local Model, Agent", out.getvalue())
        self.assertNotIn(f.read_text().strip(), out.getvalue())
        self.assertTrue(self.auth.authenticate(f.read_text().strip()).assistant)
        self.assertFalse(self.auth.authenticate(self.token("laptop")).assistant)


class TestAppLog(ConnectorCase):
    def test_names_are_logged_and_contents_are_not(self):
        st, _, h = self.post("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                      "params": {"protocolVersion": "2025-06-18",
                                                 "clientInfo": {"name": "an-app",
                                                                "version": "9"},
                                                 "capabilities": {"roots": {}}}},
                             self.web_token)
        sid = h["Mcp-Session-Id"]
        r = urllib.request.Request(self.url + "/mcp", data=json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "remember", "_meta": {"some/key": "secret value"},
                "arguments": {"title": "t", "content": "private text"}}}).encode(),
            headers={"Authorization": "Bearer " + self.web_token, "X-Extra": "hidden",
                     "Content-Type": "application/json", "Mcp-Session-Id": sid})
        urllib.request.urlopen(r).read()
        # the server logs a call just after answering it, and the set-up's
        # background sync and registry calls log too, at their own pace
        for _ in range(200):
            text = self.hub.log_path.read_text()
            mcp = [r for r in map(json.loads, text.splitlines()) if r.get("path") == "/mcp"]
            if len(mcp) >= 2:
                break
            time.sleep(0.01)
        init, call = mcp[-2:]
        self.assertEqual((init["app"], init["caps"]), ("an-app 9", ["roots"]))
        self.assertEqual((call["app"], call["meta"], call["hdr"]),
                         ("an-app 9", ["some/key"], ["x-extra"]))
        self.assertEqual(init["conn"], call["conn"])
        for secret in ("secret value", "private text", "hidden", sid, self.web_token):
            self.assertNotIn(secret, text)
        self.assertEqual(self.origin()["app"], "an-app 9")


def p_and_wal(p):
    from pathlib import Path
    return [f for f in (Path(p), Path(str(p) + "-wal")) if f.exists()]


if __name__ == "__main__":
    unittest.main()
