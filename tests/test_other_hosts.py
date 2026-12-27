"""An agent of any host names its own session: FORNIXDB_SESSION_ID."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fornixdb import answer_guard, capability as cap, tasks
from fornixdb.cli import main
from fornixdb.db import connect


class OtherHostTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.d = Path(d.name)
        self.db = str(self.d / "fornix.db")
        self.work = self.d / "work"
        self.work.mkdir()
        self.shared = str(self.d / "shared.db")
        env = mock.patch.dict(os.environ, {"FORNIXDB_SHARED_DB": self.shared,
                                           "FORNIXDB_SESSION_ID": "agent-77"})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.work)
        self.run_cli("init")
        self.run_cli("config", "registry_computer", "box")

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.rc = main(["--db", self.db, *args])
        return out.getvalue()

    def member(self, *more):
        self.run_cli("registry", "add", "gem", "--kind", "session", "--purpose",
                     "writes the report", "--place", "computer=box",
                     "--place", f"folder={self.work}", *more)

    def state(self):
        c = connect(self.shared)
        try:
            return cap.get(c, "gem")["state"]
        finally:
            c.close()

    def test_here_is_its_sign_of_life_and_ended_its_goodbye(self):
        self.member()
        self.assertIsNone(self.state())
        self.assertIn("this session is gem", self.run_cli("registry", "here"))
        st = self.state()
        self.assertEqual((st["session_id"], st["ended_at"]), ("agent-77", None))
        c = connect(self.shared)                # another host's list doesn't end it
        cap.observe(c, "box", [], reach="claude-code")
        c.close()
        self.assertIsNone(self.state()["ended_at"])
        self.run_cli("registry", "here", "--ended")
        self.assertEqual(self.rc, 0)
        self.assertTrue(self.state()["ended_at"])

    def test_a_stopped_session_can_be_ended_by_its_id(self):
        self.member()
        self.run_cli("registry", "here")
        with mock.patch.dict(os.environ, {"FORNIXDB_SESSION_ID": "agent-78"}):
            out = self.run_cli("registry", "here")
            self.assertIn("not a member", out)
            self.assertIn("If session agent-77 no longer runs", out)
        self.assertIn("noted", self.run_cli("registry", "here", "--ended"))
        with mock.patch.dict(os.environ, {"FORNIXDB_SESSION_ID": "agent-78"}):
            self.assertIn("this session is gem", self.run_cli("registry", "here"))

    def test_ended_says_when_there_was_nothing_to_end(self):
        self.member()
        self.assertIn("nothing to end", self.run_cli("registry", "here", "--ended"))
        self.run_cli("registry", "here")
        self.assertIn("goes with", self.run_cli("registry", "map", "--ended"))
        self.assertEqual(self.rc, 2)
        self.assertIsNone(self.state()["ended_at"])

    def test_here_says_when_two_ids_are_set(self):
        self.member()
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "outer"}):
            self.assertIn("both set", self.run_cli("registry", "here"))
        with mock.patch.dict(os.environ):
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            self.assertNotIn("both set", self.run_cli("registry", "here"))

    def test_a_record_replaced_from_another_project_stays_in_the_brief(self):
        for project in ("pumps", "valves"):
            self.run_cli("store", "--project", project, "--kind", "episodic", "--name", "s-1",
                         "--gist", f"worked on the {project}")
        self.assertIn("worked on the pumps", self.run_cli("brief", "--project", "pumps"))
        self.assertIn("worked on the valves", self.run_cli("brief", "--project", "valves"))

    def test_a_folder_without_a_computer_is_on_this_one(self):
        out = self.run_cli("registry", "add", "gem", "--kind", "session", "--purpose", "reports",
                           "--place", f"folder={self.work}")
        self.assertIn("listed on this one, box", out)
        self.assertIn("this session is gem", self.run_cli("registry", "here"))
        out = self.run_cli("registry", "set", "gem", "--place", f"folder={self.work}")
        self.assertIn("one place only", out)

    def test_a_folder_inside_another_place_is_left_there(self):
        out = self.run_cli("registry", "add", "disk", "--kind", "program", "--purpose", "files",
                           "--place", "server=nas", "--place", "folder=/data/x")
        self.assertIn("listed disk", out)
        self.assertNotIn("listed on this one", out)
        c = connect(self.shared)
        self.addCleanup(c.close)
        self.assertEqual([p["kind"] for p in cap.get(c, "disk")["location"]], ["server", "folder"])

    def test_the_same_through_the_agents_tool(self):
        from fornixdb.adapters.mcp_server import FornixMCP
        mcp = FornixMCP(self.db)
        self.addCleanup(lambda: [st.conn.close() for _, st in mcp.stores])
        out = mcp.update_provider("gem", "add", {"kind": "session", "purpose": "reports",
                                                 "location": [f"folder={self.work}"]})
        self.assertIn("listed on this one, box", out)
        self.assertIn("this session is gem", self.run_cli("registry", "here"))

    def mcp(self, *tools, **env):
        """What an agent of another host with only the MCP tools sends, and the
        answers; `during` is the member's state while the connection is open."""
        import subprocess
        e = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")}
        e.update(PYTHONPATH=os.pathsep.join(sys.path), **env)
        p = subprocess.Popen([sys.executable, "-m", "fornixdb.adapters.mcp_server", "--db", self.db],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                             env=e, cwd=self.work)
        out = []
        with p:
            for i, t in enumerate(tools, 1):
                p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                                          "params": {"name": t, "arguments": {}}}) + "\n")
                p.stdin.flush()
                out.append(json.loads(p.stdout.readline())["result"]["content"][0]["text"])
            self.during = self.state()
            p.stdin.close()
            p.wait(30)
        return out

    def test_an_agent_with_only_the_tools_is_seen_while_it_runs(self):
        self.member()
        said = self.mcp("startup_context")[0]
        self.assertIn("registry: this session is gem", said)
        self.assertEqual((self.during["session_id"], self.during["ended_at"]), ("agent-77", None))
        self.assertTrue(self.state()["ended_at"])

    def test_a_busy_registry_does_not_hold_up_a_call(self):
        import time
        from fornixdb.adapters.mcp_server import FornixMCP
        self.member()
        mcp = FornixMCP(self.db)
        self.addCleanup(lambda: [st.conn.close() for _, st in mcp.stores])
        conn = mcp._registry()[1].conn
        wait = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        other = connect(self.shared)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        t = time.monotonic()
        mcp.sign_of_life()
        self.assertLess(time.monotonic() - t, 2)        # an ordinary write waits 5 s
        other.rollback()
        self.assertIsNone(self.state())
        self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], wait)
        mcp.sign_of_life()                              # the next call tries again
        self.assertEqual(self.state()["session_id"], "agent-77")

    def test_without_a_name_of_its_own_nothing_is_recorded(self):
        self.member()
        said = self.mcp("startup_context", FORNIXDB_SESSION_ID="")[0]
        self.assertNotIn("this session is", said)
        self.assertIsNone(self.during)

    def test_a_session_name_tells_two_apart(self):
        self.member("--place", "session-name=one")
        self.assertIn("not a member", self.run_cli("registry", "here"))
        with mock.patch.dict(os.environ, {"FORNIXDB_SESSION_NAME": "one"}):
            self.assertIn("this session is gem", self.run_cli("registry", "here"))

    def test_no_member_says_where_it_looked(self):
        self.member("--place", "session-name=one")
        self.assertIn("Looked for a member at box / folder", self.run_cli("registry", "here"))

    def test_ended_needs_the_session_to_be_named(self):
        self.member()
        self.run_cli("registry", "here")
        with mock.patch.dict(os.environ, {"FORNIXDB_SESSION_ID": "",
                                          "CLAUDE_CODE_SESSION_ID": "agent-77"}):
            self.assertIn("FORNIXDB_SESSION_ID", self.run_cli("registry", "here", "--ended"))
        self.assertEqual(self.rc, 2)
        self.assertIsNone(self.state()["ended_at"])

    def test_it_wins_over_an_inherited_id_and_means_an_agent(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "outer"}):
            self.assertEqual(tasks.session_id(), "agent-77")
        self.assertEqual(answer_guard.caller({"FORNIXDB_SESSION_ID": "x"}), "agent")
        self.assertEqual(answer_guard.caller({}), "script")

    def test_memory_value_reads_the_stores_own_transcripts(self):
        """The agent's tool looks where the command looks, not always at one host's folder."""
        from fornixdb.adapters.mcp_server import FornixMCP
        from fornixdb.multistore import set_config
        mcp = FornixMCP(self.db)
        self.addCleanup(lambda: [st.conn.close() for _, st in mcp.stores])
        seen = []

        def report(store, *, transcripts=None, **kw):
            seen.append(transcripts)
            return {}
        with mock.patch("fornixdb.value.report", report), \
                mock.patch("fornixdb.value.format_report", lambda r: ""), \
                mock.patch.dict(os.environ):
            os.environ.pop("FORNIXDB_TRANSCRIPTS", None)
            set_config(mcp.store, "transcripts_path", "/its/own")
            mcp.memory_value()
            set_config(mcp.store, "transcripts_path", "off")
            mcp.memory_value()
        self.assertEqual(seen, ["/its/own", None])

    def test_the_guides_commands_carry_a_session(self):
        """INTEGRATION.md, "Any other host": each line runs, and the next session's
        brief shows the session once, with its last record."""
        import shlex
        doc = Path(__file__).resolve().parent.parent / "INTEGRATION.md"
        if not doc.exists():
            self.skipTest("the guide is not beside these tests")
        guide = doc.read_text(encoding="utf-8")
        block = guide.split("### Any other host", 1)[1].split("```bash\n", 1)[1].split("```", 1)[0]
        lines = block.replace("\\\n", " ").replace("${FORNIXDB_SESSION_ID:?}", "agent-77").splitlines()
        cmds = [shlex.split(x, comments=True) for x in lines if x.startswith("fornixdb ")]
        self.assertEqual(len(cmds), 6)
        record = next(c for c in cmds if "episodic" in c)
        early = [("Started on the pumps" if a.startswith("Checked") else a) for a in record]
        for c in [early, *cmds]:
            self.run_cli(*c[1:])
            # `registry here` answers 1 for a session that is no member, as here
            self.assertIn(self.rc, (0, 1) if c[1] == "registry" else (0,), c)
        brief = self.run_cli("brief", "--project", "pumps")
        self.assertIn("seal ordered", brief)
        self.assertNotIn("Started on the pumps", brief)
        self.assertIn("Started on the pumps", self.run_cli("timeline", "today"))
        self.assertIn("seal type B", self.run_cli("recall", "which seal for the north pump"))


if __name__ == "__main__":
    unittest.main()
