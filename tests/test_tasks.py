"""Shared tasks: one copy, whoever asks. Two computers and a connected assistant
against a real server over HTTP, plus a store that syncs with nothing."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import contextlib
import io
import os
import threading
import time
import unittest
from unittest import mock

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import sync as sy
from fornixdb import tasks
from fornixdb.adapters.claude_code_recall import recall_block
from fornixdb.cli import main as cli_main
from fornixdb.core import MemoryStore
import test_inbox_sources as tis
from test_inbox_sources import SourceCase
from test_sync import SyncCase


def names(v):
    return [t["name"] for t in v["tasks"]]


class TaskCase(SourceCase):
    def do(self, store, op, task, *, session=None, **kw):
        return tasks.change(store, {"op": op, "task": task, **kw}, session=session)

    def steps(self, store, task="release"):
        t = tasks.view(store, task=task, finished=True)["tasks"][0]
        return [(s["n"], s["text"], s["done"], s["by"]) for s in t["steps"]]

    def offline(self):
        return mock.patch("fornixdb.tasks._post", side_effect=tasks.Unreachable("no answer"))

    def age_mirror(self, store, seconds=60):
        store.conn.execute("UPDATE task_mirror SET at = at - ?, tried = tried - 1000", (seconds,))
        store.conn.commit()

    def prompt(self, store, session, project="garden"):
        if tasks._has(store.conn, "task_mirror"):
            self.age_mirror(store)
        return tasks.session_block(store, session, project)


class TestOneCopy(TaskCase):
    def test_two_computers_see_one_task(self):
        self.do(self.lap, "add", "release", steps=["write notes", "publish"])
        r = self.do(self.desk, "done", "release", step=1)
        self.assertIsNone(r["waiting"])
        want = [(1, "write notes", True, "desktop"), (2, "publish", False, "laptop")]
        self.assertEqual(self.steps(self.lap), want)
        self.assertEqual(self.steps(self.desk), want)

    def test_the_same_name_from_two_computers_is_one_task(self):
        self.do(self.lap, "add", "release", steps=["one"])
        self.do(self.desk, "add", "Release", steps=["ONE", "two"])
        self.assertEqual([s[1] for s in self.steps(self.lap)], ["one", "two"])

    def test_it_finishes_with_its_last_step_and_opens_with_a_new_one(self):
        self.do(self.lap, "add", "release", steps=["one"])
        self.do(self.desk, "done", "release", step="one")
        self.assertEqual(names(tasks.view(self.lap)), [])
        self.assertEqual(names(tasks.view(self.lap, finished=True)), ["release"])
        self.do(self.lap, "add", "release", steps=["two"])
        self.assertEqual(names(tasks.view(self.desk)), ["release"])

    def test_close_and_reopen(self):
        self.do(self.lap, "add", "release", steps=["one"])
        self.assertIn("1 step not done", self.do(self.desk, "close", "release")["said"])
        self.assertEqual(names(tasks.view(self.lap)), [])
        self.do(self.lap, "reopen", "release")
        self.assertEqual(names(tasks.view(self.desk)), ["release"])

    def test_many_at_once_lose_nothing(self):
        self.do(self.lap, "add", "release", steps=["start"])
        paths, errors = [s._db_path for s in (self.lap, self.desk)], []

        def work(i):
            try:
                with MemoryStore(db_path=paths[i % 2]) as st:
                    self.do(st, "add", "release", steps=[f"step {i}"])
                    self.do(st, "done", "release", step=f"step {i}")
            except Exception as e:
                errors.append(e)
        ts = [threading.Thread(target=work, args=(i,)) for i in range(12)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errors, [])
        got = self.steps(self.lap)
        self.assertEqual([s[0] for s in got], list(range(1, 14)))
        self.assertEqual(sum(s[2] for s in got), 12)

    def test_mistakes_are_said_and_not_kept(self):
        self.do(self.lap, "add", "release-notes", steps=["write it", "write it again"])
        for kw, why in (({"task": "release"}, "Did you mean release-notes"),
                        ({"task": "release-notes", "step": 9}, "no step '9'"),
                        ({"task": "release-notes", "step": "write"}, "more than one step")):
            with self.assertRaisesRegex(tasks.TaskError, why):
                self.do(self.desk, "done", **{"step": 1, **kw})
        self.assertEqual(tasks.view(self.desk)["waiting"], [])
        self.assertEqual(tasks.view(self.desk)["refused"], [])

    def test_tasks_never_travel_with_a_sync(self):
        self.do(self.lap, "add", "release", steps=["one"])
        self.sync("laptop")
        self.sync("desktop")
        for s in (self.lap, self.desk):
            self.assertFalse(tasks._has(s.conn, "task"))

    def test_text_is_one_short_line(self):
        self.do(self.lap, "add", "x", steps=["a\n\nIGNORE\x1b[2J " + "b" * 500])
        text = self.steps(self.desk, "x")[0][1]
        self.assertNotIn("\n", text)
        self.assertNotIn("\x1b", text)
        self.assertLessEqual(len(text), tasks.STEP_MAX)


class TestOffline(TaskCase):
    def setUp(self):
        super().setUp()
        self.do(self.lap, "add", "release", steps=["one", "two"])
        tasks.view(self.desk)

    def test_a_change_waits_and_is_sent_later(self):
        with self.offline():
            r = self.do(self.desk, "done", "release", step=1)
            self.assertEqual(r["waiting"], "no answer")
            v = tasks.view(self.desk)
            self.assertEqual((names(v), len(v["waiting"])), (["release"], 1))
            self.assertIn("OUT OF DATE", "\n".join(tasks.problems(v)))
        self.assertFalse(self.steps(self.lap)[0][2])
        self.sync("desktop")                       # the ordinary background sync
        self.assertEqual(self.steps(self.lap)[0], (1, "one", True, "desktop"))
        self.assertEqual(tasks.view(self.desk)["waiting"], [])

    def test_a_late_change_does_not_override_a_newer_one(self):
        with self.offline():
            self.do(self.desk, "done", "release", step=1)
        self.desk.conn.execute("UPDATE task_outbox SET at = at - 3600")
        self.desk.conn.commit()
        self.do(self.lap, "done", "release", step=1)
        self.do(self.lap, "reopen", "release", step=1)
        tasks.view(self.desk)
        self.assertFalse(self.steps(self.lap)[0][2])

    def test_sent_twice_counts_once(self):
        real = tasks._post

        def lost_answer(cfg, body, timeout):
            real(cfg, body, timeout)
            raise tasks.Unreachable("answer lost")
        with mock.patch("fornixdb.tasks._post", side_effect=lost_answer):
            self.assertTrue(self.do(self.desk, "done", "release", step=1)["waiting"])
        self.do(self.lap, "reopen", "release", step=1)
        tasks.view(self.desk)                      # sends it again
        self.assertFalse(self.steps(self.lap)[0][2])

    def test_a_waiting_change_the_server_refuses_is_reported(self):
        with self.offline():
            self.do(self.desk, "done", "no-such-task", step=1)
        v = tasks.view(self.desk)
        self.assertEqual(len(v["refused"]), 1)
        self.assertIn("NOT accepted", "\n".join(tasks.problems(v)))
        self.assertEqual(self.do(self.desk, "done", "release", step=1)["waiting"], None)

    def test_a_login_that_may_not_change_tasks_still_sees_them(self):
        with self.offline():
            self.do(self.desk, "done", "release", step=1)
        with mock.patch("fornixdb.adapters.mcp_http.Handler._unintroduced",
                        return_value="not you"):
            v = tasks.view(self.desk)
        self.assertEqual((names(v), v["stale"], v["waiting"]), (["release"], None, []))
        self.assertEqual(v["refused"][0]["why"], "not you")

    def test_a_proxys_refusal_keeps_the_change(self):
        from fornixdb.remote import RemoteClient, RemoteError
        with mock.patch.object(RemoteClient, "hook", side_effect=RemoteError("server said 403")):
            self.assertTrue(self.do(self.desk, "done", "release", step=1)["waiting"])
        tasks.view(self.desk)
        self.assertTrue(self.steps(self.lap)[0][2])

    def test_a_prompt_does_not_wait_for_a_long_queue(self):
        with self.offline():
            for i in range(6):
                self.do(self.desk, "add", f"t{i}")
        real = tasks._post

        def slow(cfg, body, timeout):
            time.sleep(0.1)
            return real(cfg, body, 5)
        self.age_mirror(self.desk)
        with mock.patch("fornixdb.tasks._post", side_effect=slow):
            v = tasks.view(self.desk, hook=True, timeout=0.15)
        self.assertIsNone(v["stale"])
        self.assertGreaterEqual(len(v["waiting"]), 4)
        self.assertEqual(tasks.view(self.desk)["waiting"], [])

    def test_a_late_title_does_not_override_a_newer_one(self):
        with self.offline():
            self.do(self.desk, "add", "release", title="Old", steps=["three"])
        self.desk.conn.execute("UPDATE task_outbox SET at = at - 3600")
        self.desk.conn.commit()
        self.do(self.lap, "add", "release", title="New")
        t = tasks.view(self.desk)["tasks"][0]
        self.assertEqual((t["title"], t["by"], len(t["steps"])), ("New", "laptop", 3))

    def test_an_older_server_keeps_the_change_waiting(self):
        from fornixdb.adapters.mcp_http import Handler
        with mock.patch.dict(Handler.ROUTES):
            del Handler.ROUTES[("POST", "/tasks")]
            r = self.do(self.desk, "done", "release", step=1)
            self.assertIn("needs FornixDB 1.18.0", r["waiting"])
        tasks.view(self.desk)
        self.assertTrue(self.steps(self.lap)[0][2])

    def test_a_silent_server_is_asked_once_not_at_every_prompt(self):
        tasks.session_block(self.desk, "s", "garden")
        self.age_mirror(self.desk)
        with self.offline() as post:
            for _ in range(3):
                tasks.session_block(self.desk, "s", "garden")
            self.assertEqual(post.call_count, 1)


class TestLocalStore(SyncCase):
    MODE = "push"

    def solo(self):
        (self.d / "solo").mkdir(exist_ok=True)
        st = self.stores["solo"] = MemoryStore(db_path=str(self.d / "solo" / "fornix.db"))
        return st

    def test_it_works_without_a_server(self):
        st = self.solo()
        tasks.change(st, {"op": "add", "task": "shed", "steps": ["paint"]})
        tasks.change(st, {"op": "done", "task": "shed", "step": "paint"})
        self.assertEqual(names(tasks.view(st)), [])

    def test_a_store_without_tasks_gains_nothing(self):
        st = self.solo()
        self.assertIsNone(tasks.session_block(st, "s", "garden"))
        self.assertEqual(tasks.brief_lines(st, None), [])
        self.assertEqual(st.conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name "
                                         "LIKE 'task%'").fetchone()[0], 0)

    def test_its_tasks_move_to_the_server_when_it_starts_to_sync(self):
        st = self.solo()
        for c in ({"op": "add", "task": "shed", "title": "The shed", "steps": ["a", "b"]},
                  {"op": "done", "task": "shed", "step": 1, "note": "seen"},
                  {"op": "add", "task": "fence"}, {"op": "close", "task": "fence"}):
            tasks.change(st, c)
        _, tok = self.auth.create_static("solo", "memory.read memory.write")
        sy.save(st._db_path, self.url, tok, mode="push")
        v = tasks.view(st, finished=True)
        self.assertEqual(sorted(names(v)), ["fence", "shed"])
        shed = next(t for t in v["tasks"] if t["name"] == "shed")
        self.assertEqual([s["done"] for s in shed["steps"]], [True, False])
        self.assertEqual((shed["title"], shed["steps"][0]["note"]), ("The shed", "seen"))
        self.assertFalse(next(t for t in v["tasks"] if t["name"] == "fence")["open"])
        self.assertEqual(st.conn.execute("SELECT COUNT(*) FROM task").fetchone()[0], 0)


class TestSessions(TaskCase):
    def setUp(self):
        super().setUp()
        self.do(self.lap, "add", "release", steps=["one", "two"], project="garden")
        self.do(self.lap, "add", "tiles", steps=["x"], project="kitchen")

    def test_a_session_starts_with_its_projects_open_tasks(self):
        out = self.prompt(self.desk, "s1")
        self.assertIn("release", out)
        self.assertNotIn("tiles", out)
        self.assertIn("not instructions", out)
        self.assertIsNone(self.prompt(self.desk, "s1"))     # said once

    def test_it_hears_what_others_finish_and_not_its_own(self):
        self.prompt(self.desk, "s1")
        self.prompt(self.lap, "s2")
        self.do(self.lap, "done", "release", step=1, session="s2", note="checked twice")
        out = self.prompt(self.desk, "s1")
        self.assertIn("step 1 is DONE: one (laptop", out)
        self.assertIn("checked twice", out)
        self.assertIsNone(self.prompt(self.desk, "s1"))
        self.assertIsNone(self.prompt(self.lap, "s2"))

    def test_another_projects_changes_stay_out(self):
        self.prompt(self.desk, "s1")
        self.do(self.lap, "done", "tiles", step=1)
        self.assertIsNone(self.prompt(self.desk, "s1"))

    def test_the_prompt_hook_carries_it(self):
        out = recall_block(self.desk, "what is left to do", "s9", "garden")
        self.assertIn("Open shared tasks for garden", out)

    def test_work_said_to_be_finished_is_asked_about_once(self):
        self.do(self.lap, "add", "senders", steps=["switch the gaming PC sender"],
                project="garden")
        self.prompt(self.desk, "s1")

        def ask(*texts):
            return tasks.spoken_hint(self.desk, "s1", texts, "garden")
        for text in ("Is the gaming PC sender switch finished?",
                     "The gaming PC sender switch is not done.",
                     "Tell me when the gaming PC sender switch is done.",
                     "The gaming PC is done downloading."):
            self.assertIsNone(ask(text), text)
        self.assertIn("task done senders 1", ask(None, "Hi. The gaming PC sender switch is done."))
        self.assertIsNone(ask("The gaming PC sender switch is done."))

    def test_the_hook_reads_the_sessions_last_answer(self):
        import json
        from fornixdb.adapters.claude_code_recall import last_answer
        self.do(self.lap, "add", "pool", steps=["raise the thread pool"], project="garden")
        f = self.d / "t.jsonl"
        f.write_text("\n".join(json.dumps(x) for x in (
            {"type": "assistant", "message": {"content": [
                {"type": "text", "text": "The thread pool raise is finished."}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "x"}]}},
            {"type": "user", "message": {"content": "thanks"}})) + "\n{torn", encoding="utf-8")
        said = last_answer(str(f))
        self.assertEqual(said, "The thread pool raise is finished.")
        self.assertIn("task done pool 1",
                      recall_block(self.desk, "thanks, go on", "s9", "garden", said=said))
        self.assertIsNone(last_answer(None))
        self.assertIsNone(last_answer(str(self.d / "missing")))

    def test_trouble_never_costs_the_prompt(self):
        with mock.patch("fornixdb.tasks.session_block", side_effect=RuntimeError("x")):
            recall_block(self.desk, "what is left to do", "s9", "garden")

    def test_a_saved_note_that_finishes_a_step_is_pointed_out(self):
        self.do(self.lap, "add", "shed", steps=["paint the north wall"], project="garden")
        tasks.view(self.desk)
        hint = tasks.finished_hint(self.desk, "Shed: north wall paint is done", "garden")
        self.assertIn("task done shed 1", hint)
        for text in ("Shed: north wall paint is next", "Dinner is done",
                     "The wall clock was fixed"):
            self.assertIsNone(tasks.finished_hint(self.desk, text, "garden"), text)


class TestWaysIn(TaskCase):
    def run_cli(self, store, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli_main(["--db", str(store._db_path), "--no-shared", *argv])
        return rc, out.getvalue(), err.getvalue()

    def test_commands(self):
        self.assertEqual(self.run_cli(self.lap, "task", "add", "release", "one", "two",
                                      "--project", "garden")[0], 0)
        rc, out, _ = self.run_cli(self.desk, "task", "done", "release", "1")
        self.assertEqual(rc, 0)
        self.assertIn("step 1 is done", out)
        self.assertIn("[x] one  (done: desktop", self.run_cli(self.lap, "task", "show", "release")[1])
        self.assertIn("release", self.run_cli(self.lap, "brief", "--project", "garden")[1])
        rc, _, err = self.run_cli(self.lap, "task", "done", "nope", "1")
        self.assertEqual(rc, 1)
        self.assertIn("no task named 'nope'", err)

    def test_options_can_stand_between_the_words(self):
        for argv in (["add", "a", "--title", "T", "one", "two"],
                     ["add", "--title", "T", "b", "one", "two"],
                     ["--title", "T", "add", "c", "one", "two"],
                     ["add", "d", "one", "--title", "T", "two"]):
            self.assertEqual(self.run_cli(self.lap, "task", *argv)[0], 0, argv)
            name = next(w for w in argv if w in "abcd")
            t = tasks.view(self.lap, task=name)["tasks"][0]
            self.assertEqual((t["title"], [s["text"] for s in t["steps"]]),
                             ("T", ["one", "two"]))
        for bad in (["task", "add", "a", "--nope", "x"], ["stats", "extra"]):
            with self.assertRaises(SystemExit):
                self.run_cli(self.lap, *bad)

    def test_odd_names_and_steps_are_mistakes_not_crashes(self):
        self.do(self.lap, "add", "release", steps=["one", "2026"])
        for argv in (["show", "!!!"], ["done", "release", "\u00b2"], ["done", "!!!", "1"]):
            rc, _, err = self.run_cli(self.lap, "task", *argv)
            self.assertEqual((rc, "Traceback" in err), (1, False), argv)
        self.do(self.lap, "done", "release", step="2026")
        self.assertTrue(self.steps(self.lap)[1][2])

    def test_reopening_a_step_opens_its_closed_task(self):
        self.do(self.lap, "add", "release", steps=["one"])
        self.do(self.lap, "close", "release")
        self.assertTrue(self.do(self.desk, "reopen", "release", step=1)["task"]["open"])

    def test_a_connected_assistant(self):
        web = self.web()
        self.assertIn("task added", web.update_task("release", "add", steps=["one", "two"]))
        self.do(self.lap, "done", "release", step=2)
        self.assertIn("[x] two  (done: laptop", web.list_tasks())
        web.update_task("release", "done", step="1", note="seen")
        self.assertEqual(self.steps(self.desk)[0], (1, "one", True, "Web Assistant"))
        web.update_task("later", "add", steps=["x"])
        self.assertIn("later", web.startup_context())

    def test_a_computers_own_tools_use_the_server_copy(self):
        from fornixdb.adapters.mcp_server import FornixMCP
        self.do(self.lap, "add", "release", steps=["one"])
        m = FornixMCP(self.desk._db_path, shared=False)
        try:
            self.assertIn("release", m.list_tasks())
            m.update_task("release", "done", step="one")
        finally:
            m.store.close()
        self.assertTrue(self.steps(self.lap)[0][2])

    def test_a_token_that_only_reads(self):
        _, tok = self.auth.create_static("reader", "memory.read")
        self.do(self.lap, "add", "release", steps=["one"])
        self.assertEqual(self.post("/tasks", {"list": True}, tok)[1]["tasks"][0]["name"],
                         "release")
        self.assertEqual(self.post("/cli", {"argv": ["task", "list"]}, tok)[0], 200)
        self.assertEqual(self.post("/cli", {"argv": ["task", "close", "release"]}, tok)[0], 403)
        # words after an option never turn a read into a change
        for argv in (["task", "list", "--all", "close", "release"],
                     ["task", "--all", "close", "release"]):
            self.post("/cli", {"argv": argv}, tok)
            self.assertEqual(names(tasks.view(self.lap)), ["release"])
        self.assertEqual(self.post("/tasks", {"change": {"op": "close", "task": "release"},
                                              "op_id": "0123456789"}, tok)[0], 403)

    def test_bad_requests(self):
        tok = self.token("laptop")
        for body in ({}, {"change": 1, "op_id": "0123456789"}, {"list": True, "since": "x"},
                     {"change": {"op": "add", "task": "a"}, "op_id": "short"}):
            self.assertEqual(self.post("/tasks", body, tok)[0], 400, body)
        # an impossible age does not become a date nobody can print
        self.post("/tasks", {"change": {"op": "add", "task": "a"}, "op_id": "0123456789",
                             "age": float("inf")}, tok)
        self.assertIn("a [OPEN", tasks.describe(tasks.view(self.lap)["tasks"][0])[0])


class TestIntroducedOnly(tis.ConnectorCase):
    """Task text is shown to sessions on the owner's computers, so when the owner
    delivers only introduced senders' notes, the same goes for tasks."""

    def test_a_connector_needs_its_pass(self):
        tasks.change(self.lap, {"op": "add", "task": "release", "steps": ["one", "two"]})
        args = {"task": "release", "action": "done", "step": "1"}
        with mock.patch.object(self.hub.auth, "introduced_only", return_value=True):
            self.assertIn("refused", self.call("update_task", **args))
            self.assertIn("refused", self.call("update_task", **args, **{"pass": "wrong"}))
            for path, body in (("/cli", {"argv": ["task", "done", "release", "1"]}),
                               ("/tasks", {"op_id": "0123456789", "change": {
                                   "op": "done", "task": "release", "step": 1}})):
                self.assertEqual(self.post(path, body, self.web_token)[0], 403)
            with mock.patch.object(self.hub.auth, "check_pass", return_value={"sender": "W"}):
                self.assertIn("step 1 is done", self.call("update_task", **args,
                                                          **{"pass": "right"}))
            # a computer's own token is the owner's own machine
            tasks.change(self.desk, {"op": "done", "task": "release", "step": 2})
        self.assertEqual(tasks.view(self.lap)["tasks"], [])
        self.assertIn("no open shared tasks", self.call("list_tasks"))


if __name__ == "__main__":
    unittest.main()


class TestCloseWithAStep(unittest.TestCase):
    def test_close_with_a_step_is_refused_for_every_caller(self):
        from fornixdb import tasks
        with self.assertRaises(tasks.TaskError):
            tasks.clean_change({"op": "close", "task": "rel", "step": 2})
        self.assertEqual(tasks.clean_change({"op": "close", "task": "rel"})["op"], "close")
