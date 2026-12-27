"""Remote mode: a machine's Claude Code hooks use a FornixDB server instead of
a local file — same results, the transcript stays home, offline captures wait
in an outbox, and nothing about it breaks a prompt or a tool call."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import remote as rm
from fornixdb.adapters import claude_code_cadence, claude_code_recall, \
    claude_code_session_end
from fornixdb.core import MemoryStore
from fornixdb.prospective import remind

from test_adapters import write_session
from test_mcp_http import ServerCase

RW = "memory.read memory.write"


def run_hook(mod, payload: dict, argv=()):
    out, err = io.StringIO(), io.StringIO()
    old = sys.stdin
    sys.stdin = io.StringIO(json.dumps(payload))
    try:
        with redirect_stdout(out), redirect_stderr(err):
            rc = mod.main(list(argv))
    finally:
        sys.stdin = old
    return rc, out.getvalue(), err.getvalue()


class RemoteCase(ServerCase):
    def setUp(self):
        super().setUp()
        self.home = tempfile.TemporaryDirectory()
        self._cfg = os.environ.get("FORNIXDB_REMOTE_CONFIG")
        os.environ["FORNIXDB_REMOTE_CONFIG"] = str(Path(self.home.name) / "remote.json")
        _, self.tok = self.auth.create_static("laptop", RW)
        # the hook's own --db: must stay untouched in remote mode
        self.local_db = str(Path(self.home.name) / "local.db")
        rm.save_config(self.base, self.tok)

    def tearDown(self):
        if self._cfg is None:
            os.environ.pop("FORNIXDB_REMOTE_CONFIG", None)
        else:
            os.environ["FORNIXDB_REMOTE_CONFIG"] = self._cfg
        self.home.cleanup()
        super().tearDown()

    def server_q(self, sql, *args):
        c = sqlite3.connect(self.db)
        try:
            return c.execute(sql, args).fetchall()
        finally:
            c.close()


class TestRemoteHooks(RemoteCase):
    def test_recall_runs_on_the_server(self):
        with MemoryStore(db_path=self.db) as s:
            from datetime import datetime, timedelta
            remind(s, "renew the widget certificate", "in 1 minute",
                   now=datetime.now() - timedelta(hours=1))      # due an hour ago
        rc, out, _ = run_hook(claude_code_recall,
                              {"prompt": "what is next", "session_id": "s-1",
                               "cwd": "/work/Widgets"}, ["--db", self.local_db])
        self.assertEqual(rc, 0)
        self.assertIn("renew the widget certificate", out)     # the server's reminder
        self.assertTrue(self.server_q(
            "SELECT 1 FROM meta WHERE key = 'cadence_turn_s-1'"))  # turn bumped there
        self.assertFalse(Path(self.local_db).exists())           # never opened locally

    def test_pulse_runs_on_the_server(self):
        from fornixdb.multistore import set_config
        with MemoryStore(db_path=self.db) as s:
            set_config(s, "rhythmic_recall", "on")      # off, it writes nothing
        rc, out, _ = run_hook(claude_code_cadence,
                              {"hook_event_name": "PostToolUse", "tool_name": "Read",
                               "tool_input": {"file_path": "/work/Widgets/a.py"},
                               "session_id": "s-2", "cwd": "/work/Widgets"},
                              ["--db", self.local_db])
        self.assertEqual(rc, 0)
        self.assertTrue(self.server_q(
            "SELECT 1 FROM meta WHERE key = 'cadence_episode_s-2'"))
        self.assertFalse(Path(self.local_db).exists())

    def test_session_capture_stamped_with_the_machine(self):
        with tempfile.TemporaryDirectory() as d:
            path = write_session(d)
            rc, _, err = run_hook(claude_code_session_end,
                                  {"session_id": "abc", "transcript_path": str(path)},
                                  ["--db", self.local_db])
            self.assertEqual(rc, 0)
            self.assertIn("captured #", err)
            rows = self.server_q("SELECT gist, writer, project, source_ref FROM memory "
                                 "WHERE kind = 'episodic'")
            self.assertEqual(len(rows), 1)
            gist, writer, project, ref = rows[0]
            self.assertIn("Fix the login bug", gist)
            self.assertEqual((writer, project, ref), ("laptop", "proj", str(path)))
            # resumed session: one live record on the server, not two
            with path.open("a") as fh:
                fh.write("\n" + json.dumps({"type": "user", "sessionId": "abc",
                                            "timestamp": "2026-06-03T15:00:00.000Z",
                                            "message": {"role": "user",
                                                        "content": "One more fix"}}))
            _, _, err = run_hook(claude_code_session_end,
                                 {"session_id": "abc", "transcript_path": str(path)})
        self.assertIn("refreshed #", err)
        self.assertEqual(len(self.server_q("SELECT 1 FROM memory WHERE kind='episodic' "
                                           "AND superseded_time IS NULL")), 1)
        self.assertFalse(Path(self.local_db).exists())

    def test_server_switch_still_governs_capture(self):
        from fornixdb.multistore import set_config
        with MemoryStore(db_path=self.db) as s:
            set_config(s, "session_capture", "off")
        with tempfile.TemporaryDirectory() as d:
            _, _, err = run_hook(claude_code_session_end,
                                 {"session_id": "abc",
                                  "transcript_path": str(write_session(d))})
        self.assertIn("skipped", err)
        self.assertEqual(self.server_q("SELECT COUNT(*) FROM memory")[0][0], 0)

    def test_read_only_token_cannot_drive_hooks(self):
        _, ro = self.auth.create_static("viewer", "memory.read")
        with self.assertRaisesRegex(rm.RemoteError, "403"):
            rm.RemoteClient(self.base, ro).hook("/hook/recall", {"prompt": "x"})

    def test_bad_payloads_are_400_not_500(self):
        cli = rm.RemoteClient(self.base, self.tok)
        for path, body in (("/hook/recall", {}), ("/hook/recall", {"prompt": 5}),
                           ("/hook/pulse", {"thought": ["x"]}),
                           ("/hook/session", {"session_id": "a"}),
                           ("/hook/session", {"session_id": "", "gist": "g", "detail": "",
                                              "project": None, "started": None,
                                              "ended": None, "source_ref": None})):
            with self.assertRaisesRegex(rm.RemoteError, "400"):
                cli.hook(path, body)

    def test_env_off_forces_local(self):
        os.environ["FORNIXDB_REMOTE"] = "off"
        try:
            self.assertIsNone(rm.remote_config())
            rc, _, _ = run_hook(claude_code_cadence,
                                {"tool_name": "Read", "tool_input": {"file_path": "/x"},
                                 "session_id": "s-3"}, ["--db", self.local_db])
            self.assertEqual(rc, 0)
            self.assertTrue(Path(self.local_db).exists())        # it went local
        finally:
            os.environ.pop("FORNIXDB_REMOTE", None)


class TestOffline(RemoteCase):
    def go_offline(self):
        rm.save_config("http://127.0.0.1:9", self.tok)           # nothing listens there

    def test_recall_and_pulse_add_nothing_and_journal_nothing(self):
        self.go_offline()
        rc, out, err = run_hook(claude_code_recall, {"prompt": "hello", "session_id": "s"},
                                ["--db", self.local_db])
        self.assertEqual((rc, out), (0, ""))
        self.assertIn("unreachable", err)
        rc, out, _ = run_hook(claude_code_cadence,
                              {"tool_name": "Read", "tool_input": {"file_path": "/x"},
                               "session_id": "s"}, ["--db", self.local_db])
        self.assertEqual((rc, out), (0, ""))
        self.assertFalse(Path(self.local_db).exists())
        self.assertFalse(Path(self.local_db).with_name("error_log.jsonl").exists())

    def test_capture_waits_in_the_outbox_then_flushes(self):
        with tempfile.TemporaryDirectory() as d:
            p1 = write_session(d, "one")
            p2 = write_session(d, "two")
            self.go_offline()
            _, _, err = run_hook(claude_code_session_end,
                                 {"session_id": "one", "transcript_path": str(p1)})
            self.assertIn("outbox", err)
            self.assertEqual(rm.outbox_count(), 1)
            if os.name != "nt":   # no mode bits on Windows (icacls sets the ACL)
                self.assertEqual(oct(rm.outbox_path().stat().st_mode & 0o777), "0o600")
            rm.save_config(self.base, self.tok)                   # back online
            _, _, err = run_hook(claude_code_session_end,
                                 {"session_id": "two", "transcript_path": str(p2)})
        self.assertIn("outbox: 1 sent", err)
        self.assertEqual(rm.outbox_count(), 0)
        sids = {r[0] for r in self.server_q("SELECT session_id FROM memory")}
        self.assertEqual(sids, {"one", "two"})

    def test_outbox_is_bounded(self):
        old = rm.OUTBOX_MAX
        rm.OUTBOX_MAX = 3
        try:
            for i in range(5):
                rm.spool({"session_id": f"s{i}"})
            self.assertEqual(rm.outbox_count(), 3)
            first = json.loads(rm.outbox_path().read_text().splitlines()[0])
            self.assertEqual(first["session_id"], "s2")          # oldest dropped
        finally:
            rm.OUTBOX_MAX = old


class TestRemoteConfig(RemoteCase):
    def test_saved_owner_only_and_env_wins(self):
        p = rm.config_path()
        if os.name != "nt":   # no mode bits on Windows (icacls sets the ACL)
            self.assertEqual(oct(p.stat().st_mode & 0o777), "0o600")
        os.environ["FORNIXDB_URL"] = "https://elsewhere.example.com"
        os.environ["FORNIXDB_TOKEN"] = "fdb_env"
        try:
            self.assertEqual(rm.remote_config().url, "https://elsewhere.example.com")
        finally:
            os.environ.pop("FORNIXDB_URL")
            os.environ.pop("FORNIXDB_TOKEN")
        self.assertEqual(rm.remote_config().url, self.base)

    def test_plain_http_off_box_refused(self):
        with self.assertRaises(Exception):
            rm.save_config("http://192.168.1.20:8765", self.tok)

    def test_cli_set_checks_the_token_before_saving(self):
        from fornixdb.cli import main as cli_main
        rm.clear_config()
        tf = Path(self.home.name) / "tok"
        tf.write_text("fdb_wrong\n")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc = cli_main(["--db", self.local_db, "--no-shared", "remote", "set",
                           "--to", self.base, "--token-file", str(tf)])
        self.assertEqual(rc, 1)
        self.assertFalse(rm.config_path().exists())
        tf.write_text(self.tok + "\n")
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = cli_main(["--db", self.local_db, "--no-shared", "remote", "set",
                           "--to", self.base + "/mcp", "--token-file", str(tf)])
        self.assertEqual(rc, 0)
        self.assertIn("writes as: laptop", out.getvalue())
        self.assertEqual(rm.load_config()["url"], self.base)
        self.assertNotIn(self.tok, out.getvalue())               # never echoed


def cli(*argv):
    from fornixdb.cli import main as cli_main
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            rc = cli_main(list(argv))
        except SystemExit as e:
            rc = e.code
    return rc, out.getvalue(), err.getvalue()


class TestRemoteCli(RemoteCase):
    """`fornixdb <verb>` on a remote-mode machine runs on the server: same
    command, same output, the server's store."""

    def test_store_then_recall_show_lineage_on_the_server(self):
        rc, out, _ = cli("store", "--gist", "Widgets ship on fridays", "--detail",
                         "decided at the planning review", "--name", "ship-day",
                         "--project", "Widgets")
        self.assertEqual(rc, 0)
        self.assertIn("stored #", out)
        rows = self.server_q("SELECT gist, detail, name, writer, project FROM memory")
        self.assertEqual(rows, [("Widgets ship on fridays", "decided at the planning review",
                                 "ship-day", "laptop", "Widgets")])
        rc, out, _ = cli("recall", "ship fridays")
        self.assertIn("Widgets ship on fridays", out)
        rc, out, _ = cli("show", "ship-day")
        self.assertIn("decided at the planning review", out)
        cli("store", "--gist", "Widgets ship on thursdays now", "--name", "ship-day-2")
        rc, _, err = cli("supersede", "1", "2")
        self.assertEqual(rc, 0, err)
        rc, out, _ = cli("lineage", "ship-day-2")
        self.assertIn("2 editions", out)

    def test_output_matches_running_it_on_the_server(self):
        cli("store", "--gist", "the garden gate sticks in wet weather")
        _, remote_out, _ = cli("recall", "garden gate")
        os.environ["FORNIXDB_REMOTE"] = "off"
        try:
            _, local_out, _ = cli("--db", self.db, "--no-shared", "recall", "garden gate")
        finally:
            os.environ.pop("FORNIXDB_REMOTE")
        self.assertEqual(remote_out, local_out)

    def test_project_comes_from_the_clients_folder(self):
        with MemoryStore(db_path=self.db) as s:
            for i in range(5):
                s.store(f"lens fact {i}", "d", project="Lens")
        old = os.getcwd()
        with tempfile.TemporaryDirectory() as d:
            work = Path(d, "Lens")
            work.mkdir()
            os.chdir(work)
            try:
                cli("store", "--gist", "the zoom ring was recalibrated")
            finally:
                os.chdir(old)
        self.assertEqual(self.server_q("SELECT project FROM memory WHERE gist LIKE "
                                       "'the zoom%'"), [("Lens",)])

    def test_explicit_db_of_another_store_stays_local(self):
        other = str(Path(self.home.name) / "other.db")
        rc, out, _ = cli("--db", other, "--no-shared", "store", "--gist", "local only fact")
        self.assertEqual(rc, 0)
        self.assertEqual(self.server_q("SELECT COUNT(*) FROM memory")[0][0], 0)
        with MemoryStore(db_path=other) as s:
            self.assertEqual(s.stats()["memories"], 1)

    def test_explicit_db_of_a_pushed_store_goes_to_the_server(self):
        moved = str(Path(self.home.name) / "moved.db")
        with MemoryStore(db_path=moved) as s:
            from fornixdb.push import mark_pushed
            mark_pushed(s.conn, self.base, freeze=True)
        rc, _, err = cli("--db", moved, "store", "--gist", "written after the move")
        self.assertEqual(rc, 0)
        self.assertIn("moved to", err)
        self.assertEqual(self.server_q("SELECT gist FROM memory"), [("written after the move",)])

    def test_read_scope_cannot_write(self):
        _, ro = self.auth.create_static("viewer", "memory.read")
        rm.save_config(self.base, ro)
        rc, _, err = cli("store", "--gist", "nope")
        self.assertNotEqual(rc, 0)
        self.assertIn("memory.write", err)
        rc, out, _ = cli("recall", "anything")
        self.assertEqual(rc, 0)

    def test_server_refuses_other_verbs_and_local_options(self):
        c = rm.RemoteClient(self.base, self.tok)
        for argv in (["config", "capture_mode", "off"], ["export-markdown", "/tmp/x"],
                     ["--db", "/etc/passwd", "recall", "x"], ["serve"], []):
            with self.assertRaisesRegex(rm.RemoteError, "400"):
                c.hook("/cli", {"argv": argv})

    def test_bad_arguments_are_reported_not_fatal(self):
        rc, _, err = cli("show")                    # missing ref: argparse, client side
        self.assertEqual(rc, 2)
        out = rm.RemoteClient(self.base, self.tok).hook("/cli", {"argv": ["show"]})
        self.assertEqual(out["rc"], 2)
        self.assertIn("usage", out["stderr"])

    def test_an_answer_past_the_server_limit_is_an_error_not_cut_json(self):
        from unittest import mock
        from fornixdb.adapters import mcp_http
        for n in range(6):
            cli("store", "--gist", f"a long enough gist number {n} " + "x" * 80)
        real = mcp_http._CappedIO.__init__
        with mock.patch.object(mcp_http._CappedIO, "__init__",
                               lambda self, cap=300: real(self, cap)):
            out = rm.RemoteClient(self.base, self.tok).hook(
                "/cli", {"argv": ["--json", "timeline", "today", "--max-chars", "0"]})
        self.assertEqual(out["rc"], 3)
        self.assertEqual(out["stdout"], "")
        self.assertIn("past this server's limit", out["stderr"])
        # within the limit nothing changes
        out = rm.RemoteClient(self.base, self.tok).hook(
            "/cli", {"argv": ["--json", "timeline", "today", "--max-chars", "0"]})
        self.assertEqual(out["rc"], 0)
        self.assertEqual(len(json.loads(out["stdout"])), 6)

    def test_unreachable_server_says_nothing_was_stored(self):
        rm.save_config("http://127.0.0.1:9", self.tok)
        rc, _, err = cli("store", "--gist", "offline thought")
        self.assertEqual(rc, 1)
        self.assertIn("Nothing was stored", err)

    def test_writeback_hint_names_this_machines_command(self):
        rc, out, _ = run_hook(claude_code_recall, {"prompt": "hello there",
                                                   "session_id": "hint-1"})
        self.assertIn(f"`{sys.executable} -m fornixdb store", out)
        self.assertNotIn(self.db, out)                          # not the server's path


if __name__ == "__main__":
    unittest.main()
