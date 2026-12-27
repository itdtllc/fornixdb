"""The large-answer guard: an answer over 50,000 characters reaches an AI agent
only with a reason; a script is never refused; every large answer is noted."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import answer_guard as ag
from fornixdb.adapters.mcp_server import FornixMCP
from fornixdb.cli import main as cli_main
from fornixdb.core import MemoryStore

BIG = "x" * (ag.LIMIT + 5_000)


class GuardCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = str(Path(self.dir.name) / "g.db")
        with MemoryStore(db_path=self.db) as s:
            self.big = s.store("the whole design document", BIG)
            self.small = s.store("a short fact", "a few words")
        self.log = Path(self.dir.name) / ag.LOG_NAME

    def tearDown(self):
        self.dir.cleanup()

    def run_cli(self, *argv, caller="agent", env=None):
        out, err = io.StringIO(), io.StringIO()
        e = {"FORNIXDB_CALLER": caller, **(env or {})}
        with mock.patch.dict(os.environ, e), redirect_stdout(out), redirect_stderr(err):
            try:
                rc = cli_main(["--db", self.db, "--no-shared", *argv])
            except SystemExit as x:
                rc = x.code
        return rc, out.getvalue(), err.getvalue()

    def logged(self):
        return ag.recent(self.log, 1)


class CallerTest(unittest.TestCase):
    def test_environment_decides(self):
        self.assertEqual(ag.caller({}), "script")
        self.assertEqual(ag.caller({"CLAUDECODE": "1"}), "agent")
        self.assertEqual(ag.caller({"AI_AGENT": "some-host"}), "agent")
        self.assertEqual(ag.caller({"CLAUDECODE": "1", "FORNIXDB_CALLER": "script"}), "script")
        self.assertEqual(ag.caller({"FORNIXDB_CALLER": "agent"}), "agent")
        self.assertEqual(ag.caller({"FORNIXDB_CALLER": "nonsense"}), "script")

    def test_only_reads_that_write_nothing_are_guarded(self):
        g = lambda line: ag.guarded(*ag.split(line.split()))
        for line in ("recall x", "--db a.db timeline today", "show 5", "brief",
                     "registry map", "registry show a b", "registry speech to text",
                     "task", "task list", "projects", "errors"):
            self.assertTrue(g(line), line)
        for line in ("store --gist x", "due", "projects --apply", "registry admit a",
                     "registry set a --purpose p", "task close t", "watch", "sync"):
            self.assertFalse(g(line), line)

    def test_large_is_found_and_dropped(self):
        argv = ["show", "5", "--large", "need the whole doc"]
        self.assertEqual(ag.reason_in(argv), "need the whole doc")
        self.assertEqual(ag.reason_in(["show", "5", "--large=why not"]), "why not")
        self.assertEqual(ag.drop_large(argv), ["show", "5"])
        self.assertEqual(ag.drop_large(["show", "--large=x", "5"]), ["show", "5"])


class CliTest(GuardCase):
    def test_agent_is_refused_with_size_and_advice(self):
        rc, out, err = self.run_cli("show", str(self.big))
        self.assertEqual(rc, ag.EXIT)
        self.assertEqual(out, "")
        self.assertIn("not sent", err)
        self.assertIn("50,000", err)
        self.assertIn('--large "why"', err)
        self.assertIn("read the gist with recall first", err)
        [e] = self.logged()
        self.assertEqual((e["where"], e["caller"], e["sent"]), ("cli show", "agent", False))
        self.assertGreater(e["chars"], ag.LIMIT)
        self.assertNotIn("xxxx", json.dumps(e))                # never the answer

    def test_agent_with_a_reason_gets_it_and_it_is_noted(self):
        rc, out, _ = self.run_cli("show", str(self.big), "--large", "reviewing the design")
        self.assertEqual(rc, 0)
        self.assertIn(BIG, out)
        [e] = self.logged()
        self.assertEqual((e["sent"], e["reason"]), (True, "reviewing the design"))

    def test_small_answers_are_untouched_and_not_noted(self):
        rc, out, _ = self.run_cli("show", str(self.small))
        self.assertEqual(rc, 0)
        self.assertIn("a few words", out)
        self.assertEqual(self.logged(), [])

    def test_a_script_is_never_refused_but_noted(self):
        rc, out, _ = self.run_cli("show", str(self.big), caller="script")
        self.assertEqual(rc, 0)
        self.assertIn(BIG, out)
        [e] = self.logged()
        self.assertEqual((e["caller"], e["sent"]), ("script", True))

    def test_json_is_refused_whole_never_cut(self):
        rc, out, err = self.run_cli("--json", "timeline", "today", "--max-chars", "0",
                                    "--limit", "500")
        self.assertEqual(rc, ag.EXIT)
        self.assertEqual(out, "")
        self.assertIn("--current", err)

    def test_help_and_usage_errors_still_come_out(self):
        rc, out, _ = self.run_cli("timeline", "--help")
        self.assertEqual(rc, 0)
        self.assertIn("--current", out)
        rc, _, err = self.run_cli("show")
        self.assertEqual(rc, 2)
        self.assertIn("usage", err)

    def test_writes_are_never_held(self):
        rc, out, _ = self.run_cli("store", "--gist", "written by an agent")
        self.assertEqual(rc, 0)
        self.assertIn("stored", out)

    def test_brief_and_errors_tell_the_owner(self):
        self.run_cli("show", str(self.big))
        self.run_cli("show", str(self.big), caller="script")
        _, out, _ = self.run_cli("brief", caller="script")
        self.assertIn("2 answers over 50,000 characters", out)
        self.assertIn("1 to agents (1 refused), 1 to scripts", out)
        _, out, _ = self.run_cli("errors", "--large-answers", caller="script")
        self.assertIn("REFUSED", out)
        self.assertIn("cli show", out)


class McpTest(GuardCase):
    def call(self, name, **args):
        m = FornixMCP(db_path=self.db, shared=False)
        try:
            r = m.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": name, "arguments": args}})["result"]
        finally:
            m.store.close()
        return r["isError"], r["content"][0]["text"]

    def test_show_memory_over_the_limit_needs_a_reason(self):
        err, text = self.call("show_memory", ref=str(self.big))
        self.assertTrue(err)
        self.assertIn("pass `large` with the reason", text)
        err, text = self.call("show_memory", ref=str(self.big), large="the owner asked for it")
        self.assertFalse(err)
        self.assertIn(BIG, text)
        self.assertEqual([e["sent"] for e in self.logged()], [False, True])

    def test_large_on_any_tool_is_harmless(self):
        err, text = self.call("list_memories", large="just in case")
        self.assertFalse(err, text)

    def test_only_show_memory_advertises_large(self):
        from fornixdb.adapters.mcp_server import TOOLS
        have = [t["name"] for t in TOOLS if "large" in t["inputSchema"].get("properties", {})]
        self.assertEqual(have, ["show_memory"])


class FixesAfterReviewTest(GuardCase):
    """1.25.1: the review of the guard (G1-G4)."""

    def test_db_equals_path_logs_beside_that_store(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"FORNIXDB_CALLER": "agent"}), \
                redirect_stdout(out), redirect_stderr(err):
            rc = cli_main([f"--db={self.db}", "--no-shared", "show", str(self.big)])
        self.assertEqual(rc, ag.EXIT)
        [e] = self.logged()
        self.assertEqual(e["where"], "cli show")
        self.assertEqual(ag.db_in(["--db=a.db", "x"]), "a.db")
        self.assertEqual(ag.db_in(["--db", "b.db", "x"]), "b.db")
        self.assertIsNone(ag.db_in(["x", "--db"]))

    def test_scripts_alone_put_no_line_in_brief(self):
        self.run_cli("show", str(self.big), caller="script")
        _, out, _ = self.run_cli("brief", caller="script")
        self.assertNotIn("over 50,000 characters", out)
        _, out, _ = self.run_cli("errors", "--large-answers", caller="script")
        self.assertIn("cli show", out)

    def test_trimming_keeps_answers_to_agents(self):
        agent = {"ts": "2026-12-21T08:00:00", "where": "cli show", "caller": "agent",
                 "chars": 60000, "sent": False}
        script = {"ts": "2026-12-21T09:00:00", "where": "cli timeline", "caller": "script",
                  "chars": 60000, "sent": True, "by": "s" * 150}
        with open(self.log, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(agent) + "\n")
            for _ in range(ag.MAX_BYTES // 200 + 50):
                fh.write(json.dumps(script) + "\n")
        ag.record(self.db, where="cli recall", chars=60000, sent=True, caller_kind="script")
        lines = [json.loads(x) for x in self.log.read_text().splitlines()]
        self.assertLess(self.log.stat().st_size, ag.MAX_BYTES)
        self.assertEqual(lines[0]["caller"], "agent")       # the oldest agent record stayed
        self.assertEqual(lines[-1]["where"], "cli recall")

    def test_other_commands_are_counted_never_refused(self):
        def loud(argv):
            print(BIG)
            return 0
        with mock.patch("fornixdb.cli._main", side_effect=loud):
            rc, out, _ = self.run_cli("dream")
        self.assertEqual(rc, 0)
        self.assertIn(BIG, out)
        [e] = self.logged()
        self.assertEqual((e["where"], e["caller"], e["sent"]), ("cli dream", "agent", True))
        self.assertTrue(ag.counted("dream"))
        self.assertFalse(ag.counted("serve"))

    def test_a_server_answer_too_large_is_not_called_missing(self):
        got = {"url": "https://example.test", "rc": 3, "stdout": "",
               "stderr": "fornixdb: the answer is too large to send\n"}
        with mock.patch("fornixdb.sync.hosted_read", return_value=got):
            rc, out, err = self.run_cli("show", "99999", caller="script")
        self.assertEqual(rc, 3)
        self.assertIn("too large", err)
        self.assertNotIn("no memory", err)

    def test_counter_passes_the_stream_through(self):
        real = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        c = ag.Counter(real)
        self.assertEqual(c.encoding, "utf-8")
        self.assertTrue(c.writable())
        c.write("abc")
        self.assertEqual(c.n, 3)


class McpWritesTest(GuardCase):
    def test_a_tool_that_writes_is_never_refused(self):
        m = FornixMCP(db_path=self.db, shared=False)
        try:
            self.assertIsNone(m._guard("remember", BIG, None))
            self.assertIsNotNone(m._guard("recall_memory", BIG, None))
        finally:
            m.store.close()
        self.assertEqual([e["sent"] for e in self.logged()], [True, False])


if __name__ == "__main__":
    unittest.main()
