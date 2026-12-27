"""What a person has not seen yet stays: a due reminder, a task change the
server would not take, a member that changed between the screen and the yes."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import capability as cap
from fornixdb import prospective, tasks
from fornixdb import registry_run as rr
from fornixdb import registry_sync as rs
from fornixdb import sync as sy
from fornixdb.adapters import claude_code_cadence, claude_code_recall, claude_code_session_end
from fornixdb.cli import main as cli_main
from fornixdb.core import MemoryStore
from fornixdb.multistore import set_config
from fornixdb.proactive import proactive_recall
from fornixdb.remote import RemoteClient, RemoteError
from test_registry_run import RunCase, T
from test_registry_sync import RegCase
from test_sync import SyncCase
from test_tasks import TaskCase, names

NOW = datetime(2026, 7, 10, 12, 0)
LATER = NOW + timedelta(minutes=1)


class StoreCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "t.db"
        self.s = MemoryStore(db_path=self.path)
        self.addCleanup(self.s.close)


class ReminderTest(StoreCase):
    def past(self, **kw):
        return prospective.remind(self.s, "water the plants", "in 1 minute",
                                  now=datetime.now() - timedelta(hours=1), **kw)

    def test_a_failing_memory_part_still_says_the_reminder(self):
        self.past()
        set_config(self.s, "proactive_recall", "on")
        set_config(self.s, "proactive_recall_limit", "three")
        out = proactive_recall(self.s, "tell me about the garden plan", session_id="a")
        self.assertIn("water the plants", out)
        with self.assertRaises(ValueError):      # nothing to save: the fault is not hidden
            proactive_recall(self.s, "tell me about the garden plan", session_id="a")

    def test_the_hook_prints_before_the_work_that_follows(self):
        self.past()
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", io.StringIO()), \
                mock.patch("fornixdb.adapters.claude_code_recall.recall_block",
                           return_value="the reminder"), \
                mock.patch("fornixdb.adapters.claude_code_sessions.on_prompt",
                           side_effect=RuntimeError("late")):
            claude_code_recall.main(["--db", str(self.path), "--prompt", "hello there"])
        self.assertEqual(out.getvalue(), "the reminder\n")

    def urgent(self):
        prospective.remind(self.s, "take the pills", "in 1 minute", urgent=True, now=NOW)

    def due(self, minutes, session):
        return len(prospective.due(self.s, LATER + timedelta(minutes=minutes), session=session))

    def test_only_a_session_that_showed_it_closes_an_urgent_one(self):
        self.urgent()
        self.assertEqual(self.due(0, "s1"), 1)
        self.assertEqual(prospective.ack(self.s, session="s2"), 0)
        self.assertEqual(prospective.ack(self.s, session="s"), 0)      # no part of an id
        self.assertEqual(self.due(10, "s2"), 1)                        # it comes back
        self.assertEqual(prospective.ack(self.s, session="s1"), 1)     # shown there first
        self.assertEqual(self.due(30, "s2"), 0)

    def test_a_host_that_names_no_session_closes_as_before(self):
        self.urgent()
        self.due(0, "s1")
        self.assertEqual(prospective.ack(self.s), 1)

    def test_one_shown_by_such_a_host_is_closed_by_any(self):
        self.urgent()
        self.due(0, None)
        self.assertEqual(prospective.ack(self.s, session="s1"), 1)

    def test_a_new_round_forgets_who_saw_the_last(self):
        self.urgent()
        for i in range(prospective.DEFAULT_NAG_MAX):
            self.due(i * 10, "s1")
        self.assertEqual(len(prospective.unacknowledged(self.s, LATER + timedelta(hours=2))), 1)
        self.due(180, "s2")
        self.assertEqual(prospective.ack(self.s, session="s1"), 0)

    def test_a_version_14_store_gains_the_column(self):
        self.urgent()
        self.s.conn.execute("ALTER TABLE prospective DROP COLUMN delivered_to")
        self.s.conn.execute("UPDATE meta SET value = '14' WHERE key = 'schema_version'")
        self.s.conn.commit()
        self.s.close()
        self.s = MemoryStore(db_path=self.path)
        self.addCleanup(self.s.close)
        self.assertEqual(self.due(0, "s1"), 1)


class HookTest(StoreCase):
    def test_a_beat_that_is_off_writes_nothing(self):
        before = self.s.conn.total_changes
        for _ in range(2):
            self.assertIsNone(claude_code_cadence.pulse_block(self.s, "Bash make the garden",
                                                              "s1", None))
        self.assertEqual(self.s.conn.total_changes, before)

    def test_input_that_is_no_object_counts_as_empty(self):
        for hook in (claude_code_cadence, claude_code_recall, claude_code_session_end):
            with mock.patch("sys.stdin", io.StringIO("[1, 2]")), \
                    mock.patch("sys.stdout", io.StringIO()), \
                    mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(hook.main(["--db", str(self.path)]), 0, hook.__name__)


class RefusedForNowTest(TaskCase):
    REFUSALS = ("403 changing a task needs memory.write", "403 insufficient_scope",
                "403 this is an assistant's token: a computer needs its own",
                "409 store is frozen (read-only)")

    def setUp(self):
        super().setUp()
        self.do(self.lap, "add", "release", steps=["one", "two"], project="garden")

    def refusing(self, why):
        real = RemoteClient.hook

        def hook(rc, path, body, **kw):
            if path == "/tasks" and "change" in body:
                raise RemoteError(f"server said {why}")
            return real(rc, path, body, **kw)
        return mock.patch.object(RemoteClient, "hook", hook)

    def test_a_waiting_change_goes_on_waiting(self):
        with self.offline():
            self.do(self.desk, "done", "release", step=1)
        for why in self.REFUSALS:
            with self.refusing(why):
                v = tasks.view(self.desk)
            self.assertEqual((names(v), v["stale"], len(v["waiting"]), v["refused"]),
                             (["release"], None, 1, []), why)
            self.assertIn("wait here", "\n".join(tasks.problems(v)))
        tasks.view(self.desk)
        self.assertTrue(self.steps(self.lap)[0][2])

    def test_one_typed_now_is_refused_at_once(self):
        with self.refusing(self.REFUSALS[0]), self.assertRaises(tasks.TaskError):
            self.do(self.desk, "done", "release", step=1)
        self.assertEqual(tasks.view(self.desk)["waiting"], [])

    def test_the_bookmark_waits_while_the_list_is_old(self):
        self.prompt(self.desk, "s1")
        self.do(self.lap, "done", "release", step=1, session="other")
        self.prompt(self.desk, "s2")             # another session fetched the news
        with self.offline():
            self.assertIsNone(self.prompt(self.desk, "s1"))
        self.assertIn("step 1 is DONE", self.prompt(self.desk, "s1"))


class AdoptedTest(SyncCase):
    MODE = "push"

    def solo(self):
        (self.d / "solo").mkdir(exist_ok=True)
        st = self.stores["solo"] = MemoryStore(db_path=str(self.d / "solo" / "fornix.db"))
        for c in ({"op": "add", "task": "shed", "steps": ["a", "b"]},
                  {"op": "done", "task": "shed", "step": 1}):
            tasks.change(st, c)
        _, tok = self.auth.create_static("solo", "memory.read memory.write")
        sy.save(st._db_path, self.url, tok, mode="push")
        return st

    def shed(self, v):
        return [(s["text"], s["done"]) for t in v["tasks"] for s in t["steps"]]

    def test_they_stay_listed_until_the_server_has_them(self):
        st, want = self.solo(), [("a", True), ("b", False)]
        for why in (tasks.Unreachable("no answer"), tasks.TaskError("store is frozen"),
                    tasks.TaskError("a reason nobody foresaw")):
            def post(cfg, body, timeout, why=why):
                if "change" in body or isinstance(why, tasks.Unreachable):
                    raise why
                return {"seq": 0, "tasks": [], "events": []}
            with mock.patch("fornixdb.tasks._post", side_effect=post):
                v = tasks.view(st)
                self.assertEqual(self.shed(v), want, str(why))
                self.assertEqual((len(v["waiting"]), v["refused"]), (2, []))
                tasks.shown_refusals(st.conn, v["refused"])
        v = tasks.view(st)
        self.assertEqual((self.shed(v), v["waiting"]), (want, []))


class ShownTest(RegCase):
    def member(self):
        self.add(self.lap, "tx", start_how="tx --serve")
        self.fresh(self.lap)
        return cap.shown_of(cap.get(self.lap.conn, "tx"))

    def test_unchanged_it_is_admitted(self):
        shown = self.member()
        self.assertEqual(shown, cap.shown_of(cap.get(self.server_conn(), "tx")))
        self.ch(self.lap, {"op": "admit", "name": "tx", "shown": shown}, by="owner")
        self.assertEqual(cap.get(self.server_conn(), "tx")["status"], "confirmed")

    def test_changed_since_it_is_not(self):
        shown = self.member()
        self.fresh(self.desk)
        self.ch(self.desk, {"op": "set", "name": "tx", "fields": {"start_how": "other"}})
        _, note = rs.change(self.lap.conn, self.cfg(self.lap),
                            {"op": "admit", "name": "tx", "shown": shown}, by="owner",
                            here="laptop")
        self.assertIn("start how", note)
        self.assertEqual(cap.get(self.server_conn(), "tx")["status"], "proposed")
        self.assertEqual(cap.get(self.lap.conn, "tx")["start_how"], "other")

    def test_admit_all_admits_the_others_and_says_which_changed(self):
        shown = self.member()
        self.add(self.lap, "ok", folder="/work/ok")
        ok = cap.shown_of(cap.get(self.lap.conn, "ok"))
        self.fresh(self.desk)
        self.ch(self.desk, {"op": "set", "name": "tx", "fields": {"start_how": "other"}})
        res, _ = rs.change(self.lap.conn, self.cfg(self.lap),
                           {"op": "admit_all", "names": ["ok", "tx"],
                            "shown": {"ok": ok, "tx": shown}}, by="owner", here="laptop")
        self.assertEqual((res["admitted"], [n for n, _ in res["failed"]]), (["ok"], ["tx"]))
        self.assertEqual(cap.get(self.lap.conn, "tx")["status"], "proposed")

    def test_a_waiting_registry_change_outlives_a_read_only_login(self):
        self.member()
        with mock.patch("fornixdb.registry_sync._post", side_effect=rs.Unreachable("no")):
            self.ch(self.lap, {"op": "set", "name": "tx", "fields": {"good_at": "tea"}})
        real = rs._post

        def post(cfg, body, timeout):
            if (body.get("change") or {}).get("op") == "set":
                raise rs.Refused("changing the registry needs memory.write", 403)
            return real(cfg, body, timeout)
        with mock.patch("fornixdb.registry_sync._post", side_effect=post):
            self.fresh(self.lap)
        self.assertEqual(rs.refused(self.lap.conn), [])
        self.fresh(self.lap)
        self.assertEqual(cap.get(self.server_conn(), "tx")["good_at"], "tea")


class WaitingChangeTest(StoreCase):
    def setUp(self):
        super().setUp()
        cap.add(self.s.conn, "t", purpose="turns speech into text", by="x", effect="local")
        cap.confirm(self.s.conn, "t")

    def wait(self, ch):
        pid = cap.get(self.s.conn, "t")["id"]
        self.s.conn.execute("INSERT OR REPLACE INTO reg_pending VALUES (?, ?, 'x', 1)",
                            (pid, json.dumps(ch)))
        self.s.conn.commit()

    def test_a_key_that_is_no_field_is_refused(self):
        for key in ("purpose = 'changed', good_at", "status", "confirmed_by"):
            self.wait({key: "x"})
            with self.assertRaises(cap.RegistryError):
                cap.confirm(self.s.conn, "t")
            self.assertEqual(cap.get(self.s.conn, "t")["purpose"], "turns speech into text")

    def test_no_line_in_it_is_the_owners_already(self):
        self.wait({"rules": [{"text": "only at night", "by": "owner", "at": 1, "as": "root"}]})
        self.assertEqual(cap.rule_items(cap.confirm(self.s.conn, "t"))[0]["as"], "suggested")

    def test_clearing_a_field_still_works(self):
        cap.set_fields(self.s.conn, "t", by="x", effect="", start_how="")
        self.assertIsNone(cap.confirm(self.s.conn, "t")["effect"])

    def test_the_check_line_of_an_admitted_member_waits(self):
        p = cap.set_fields(self.s.conn, "t", by="x", check_how="curl it", good_at="speech")
        self.assertEqual((p["check_how"] or None, p["good_at"]), (None, "speech"))
        self.assertEqual(cap.confirm(self.s.conn, "t")["check_how"], "curl it")


class QuietTest(RunCase):
    def test_a_quiet_member_that_never_comes_up_is_given_up(self):
        self.member("notes", run="always")
        self.up("notes", "s1", T)
        t = T + 2 * 86400
        rr.starting(self.conn, "notes", by="ops", here=self.comp, now=t)
        after = t + rr.CLAIM + 5
        self.assertEqual(self.st("notes", after)["kind"], "gave-up")
        with self.assertRaises(cap.RegistryError):
            rr.starting(self.conn, "notes", by="ops", here=self.comp, now=after)
        rr.lift(self.conn, "notes", by="owner")
        self.assertEqual(self.st("notes", after)["kind"], "quiet")


class OwnerTerminalTest(StoreCase):
    def test_a_session_with_a_terminal_is_not_the_owner(self):
        cap.add(self.s.conn, "t", purpose="turns speech into text", by="x")
        out, err, tty = io.StringIO(), io.StringIO(), io.StringIO("")
        out.isatty = tty.isatty = lambda: True
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "s1"}), \
                mock.patch("sys.stdin", tty), mock.patch("sys.stdout", out), \
                mock.patch("sys.stderr", err), \
                mock.patch("builtins.input", side_effect=AssertionError("asked")):
            for words in (["admit", "t"], ["admit", "--all"], ["decline", "t"],
                          ["remove-rule", "t"]):
                rc = cli_main(["--db", str(self.path), "--no-shared", "registry", *words])
                self.assertEqual(rc, 2, words)
        self.assertEqual(cap.get(self.s.conn, "t")["status"], "proposed")


# imported only to build on: their own tests run in their own files
del RunCase, RegCase, SyncCase, TaskCase

if __name__ == "__main__":
    unittest.main()
