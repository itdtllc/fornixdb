"""The failure journal (errlog): a failure that a caller swallows — a hook, a
background program, an MCP call — is still written down beside the store and
read back by `brief`, `doctor` and `errors`."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

os.environ["FORNIXDB_VECTORS"] = "off"
os.environ["FORNIXDB_TRANSCRIPTS"] = "off"

from fornixdb import cli, errlog
from fornixdb.adapters import claude_code_session_end as session_end
from fornixdb.adapters.mcp_server import FornixMCP
from fornixdb.core import MemoryStore
from fornixdb.doctor import diagnose


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli.main(list(argv))
    return rc, out.getvalue(), err.getvalue()


class TestJournal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "s.db"
        self.log = Path(self.tmp.name) / errlog.LOG_NAME

    def tearDown(self):
        self.tmp.cleanup()

    def test_path_is_beside_the_store(self):
        self.assertEqual(errlog.path_for(self.db), self.log)
        self.assertIsNone(errlog.path_for(":memory:"))
        self.assertIsNone(errlog.path_for("/no/such/dir/s.db"))   # never mkdirs

    def test_record_then_recent_and_summary(self):
        errlog.record(self.db, "cli store", RuntimeError("disk full\n  at x"))
        errs = errlog.recent(self.log)
        self.assertEqual(len(errs), 1)
        self.assertEqual((errs[0]["where"], errs[0]["error"], errs[0]["message"]),
                         ("cli store", "RuntimeError", "disk full at x"))
        line = errlog.summary_line(self.log)
        self.assertIn("1 FornixDB failure in the last 24h", line)
        self.assertIn("RuntimeError: disk full", line)
        if os.name != "nt":   # no mode bits on Windows (icacls sets the ACL)
            self.assertEqual(oct(self.log.stat().st_mode & 0o777), "0o600")

    def test_old_entries_fall_out_of_the_window(self):
        old = (datetime.now() - timedelta(days=3)).isoformat(timespec="seconds")
        self.log.write_text(json.dumps({"ts": old, "where": "x", "error": "E",
                                        "message": "m"}) + "\n")
        self.assertEqual(errlog.recent(self.log, 24), [])
        self.assertIsNone(errlog.summary_line(self.log))
        self.assertEqual(len(errlog.recent(self.log, 24 * 7)), 1)

    def test_journal_never_raises(self):
        errlog.record("/no/such/dir/s.db", "cli x", RuntimeError("y"))
        self.assertEqual(errlog.recent(Path("/no/such/dir") / errlog.LOG_NAME), [])
        self.log.write_text("not json\n{\"ts\": 5}\n")
        self.assertEqual(errlog.recent(self.log), [])

    def test_journal_stays_bounded(self):
        with mock.patch.object(errlog, "MAX_BYTES", 2000):
            for i in range(100):
                errlog.record(self.db, "cli store", RuntimeError(f"failure {i}"))
        self.assertLess(self.log.stat().st_size, 4000)
        self.assertIn("failure 99", self.log.read_text())


class TestCallersJournal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "s.db"
        self.log = Path(self.tmp.name) / errlog.LOG_NAME
        run_cli("--db", str(self.db), "--no-shared", "init")

    def tearDown(self):
        self.tmp.cleanup()

    def test_cli_failure_is_raised_and_journaled_without_the_content(self):
        with mock.patch.object(MemoryStore, "store",
                               side_effect=RuntimeError("database is locked")):
            with self.assertRaises(RuntimeError):
                run_cli("--db", str(self.db), "--no-shared", "store",
                        "--gist", "a private gist that must not be copied")
        text = self.log.read_text()
        self.assertIn('"where": "cli store"', text)
        self.assertIn("database is locked", text)
        self.assertNotIn("private gist", text)

    def test_handled_refusals_are_not_failures(self):
        # a bad --when is answered to the caller (exit 1), not a crash
        rc, _, _ = run_cli("--db", str(self.db), "--no-shared", "remind", "x",
                           "--when", "whenever")
        self.assertEqual(rc, 1)
        self.assertFalse(self.log.exists())

    def test_hook_failure_is_swallowed_but_journaled(self):
        transcript = Path(self.tmp.name) / "t.jsonl"
        transcript.write_text("")
        payload = json.dumps({"session_id": "s1",
                              "transcript_path": str(transcript)})
        with mock.patch.object(session_end, "capture_session",
                               side_effect=RuntimeError("boom")), \
                mock.patch("sys.stdin", io.StringIO(payload)), \
                redirect_stderr(io.StringIO()):
            rc = session_end.main(["--db", str(self.db)])
        self.assertEqual(rc, 0)                 # still never looks like an error
        self.assertEqual(errlog.recent(self.log)[0]["where"], "hook session-end")

    def test_mcp_failure_is_a_tool_result_and_journaled(self):
        srv = FornixMCP(db_path=self.db, shared=False)
        try:
            with mock.patch.object(FornixMCP, "recall_memory",
                                   side_effect=RuntimeError("kaput")):
                r = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": "recall_memory",
                                           "arguments": {"query": "x"}}})
            self.assertTrue(r["result"]["isError"])
        finally:
            srv.store.close()
        self.assertEqual(errlog.recent(self.log)[0]["where"], "mcp recall_memory")

    def test_brief_doctor_and_errors_read_it_back(self):
        errlog.record(self.db, "hook session-end", RuntimeError("boom"))
        _, out, _ = run_cli("--db", str(self.db), "--no-shared", "brief")
        self.assertIn("1 FornixDB failure in the last 24h", out)
        _, out, _ = run_cli("--db", str(self.db), "--no-shared", "errors")
        self.assertIn("hook session-end  RuntimeError: boom", out)
        with MemoryStore(db_path=self.db) as s:
            rows = diagnose(s, host_paths=())
        self.assertTrue(any("FornixDB failure" in r["msg"] and r["level"] == "warn"
                            for r in rows))

    def test_quiet_store_says_so(self):
        _, out, _ = run_cli("--db", str(self.db), "--no-shared", "errors")
        self.assertIn("no FornixDB failures", out)
        _, out, _ = run_cli("--db", str(self.db), "--no-shared", "brief")
        self.assertNotIn("FornixDB failure", out)


if __name__ == "__main__":
    unittest.main()
