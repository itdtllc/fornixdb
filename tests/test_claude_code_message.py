"""The hook after a message to a registry member: says once how to record how it
went, writes nothing to the registry, and is silent for everything else."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import io
import json
import os
import shlex
import sqlite3
import sys
import threading
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import capability as cap
from fornixdb import doctor
from fornixdb import registry_goal as rg
from fornixdb.adapters import claude_code_cadence as cadence
from fornixdb.adapters import claude_code_message as msg
from fornixdb.multistore import set_config
from fornixdb.tokens import estimate_tokens
from test_registry_run import RunCase, T

SID = "aaaaaaaa-0000-0000-0000-000000000001"
HOUR = 3600


class MessageCase(RunCase):
    def setUp(self):
        super().setUp()
        self.member("photo-sorter", "photos")
        self.member("chart-maker", "report")
        self.host = Path(self.dir.name) / "host"
        (self.host / "sessions").mkdir(parents=True)
        for p in (mock.patch.dict(os.environ, {
                    "CLAUDE_CONFIG_DIR": str(self.host), "CLAUDE_CODE_SESSION_ID": SID,
                    "FORNIXDB_SHARED_DB": str(Path(self.dir.name) / "none.db")}),
                  mock.patch("fornixdb.remote.remote_config", return_value=None),
                  mock.patch("fornixdb.sync.maybe_background"),
                  mock.patch("fornixdb.capability.this_computer", return_value=self.comp)):
            p.start()
            self.addCleanup(p.stop)

    def payload(self, to="photo-sorter", folder="other", **kw):
        return {"hook_event_name": "PostToolUse", "tool_name": "SendMessage", "session_id": SID,
                "cwd": str(self.work / folder), "transcript_path": None,
                "tool_input": {"to": to, "message": "sort the batch", "summary": "sort"},
                "tool_response": {"success": True, "message": "sent"}, **kw}

    def note(self, to="photo-sorter", now=T, **kw):
        return msg.note(self.payload(to, **kw), self.path, now)

    def transcript(self, *lines):
        p = Path(self.dir.name) / "t.jsonl"
        p.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
        return str(p)

    def errors(self):
        p = self.path.with_name("error_log.jsonl")
        return p.read_text().splitlines() if p.exists() else []

    def session_file(self, sid, name):
        (self.host / "sessions" / f"{sid}.json").write_text(json.dumps(
            {"pid": 1, "sessionId": sid, "name": name, "cwd": str(self.work / "photos")}))


class Speaks(MessageCase):
    def test_every_way_to_name_a_member(self):
        cap.rename(self.conn, "chart-maker", "graph-maker", by="owner", owner=True)
        self.up("photos", "s-photos", T)
        self.session_file("s-photos", "Sorting Window")
        for i, (to, name) in enumerate((
                ("photo-sorter", "photo-sorter"), ("Photo-Sorter [3fa9c1]", "photo-sorter"),
                ("chart-maker", "graph-maker"), ("sorting window", "photo-sorter"))):
            line = self.note(to, now=T + i * 25 * HOUR)
            self.assertIn(f"] {name} is a member", line or "", to)
        self.assertEqual(self.errors(), [])

    def test_once_a_day(self):
        self.assertTrue(self.note())
        self.assertIsNone(self.note("chart-maker", now=T + 60))
        self.assertIsNone(self.note(now=T + 23 * HOUR))
        self.assertTrue(self.note(now=T + 25 * HOUR))

    def test_two_hooks_at_once_say_it_once(self):
        said, gate = [], threading.Barrier(4)

        def go():
            gate.wait()
            said.append(self.note())
        ts = [threading.Thread(target=go) for _ in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sum(bool(s) for s in said), 1)

    def test_the_command_in_the_line_works(self):
        with mock.patch("fornixdb.proactive.WRITE_CMD") as w:
            w.get.return_value = "CMD"
            line = self.note()
        cmd = line.split("`")[1]
        self.assertTrue(line.isascii())
        self.assertNotIn("|", cmd)
        self.assertLessEqual(estimate_tokens(line), 130)
        words = shlex.split(cmd)
        self.assertEqual(words[:2], ["CMD", "registry"])
        rc, _, err = self.cli(*words[2:])
        self.assertEqual(rc, 0, err)
        g = rg.latest(self.conn)[0]
        self.assertEqual((rg.result(g), [p["name"] for p in rg.parts(self.conn, g["uid"])]),
                         ("done", ["photo-sorter"]))


class OpenGoal(MessageCase):
    def opened(self, folder="other"):
        """Opened with the command line, as the session the hook is told of."""
        cwd = os.getcwd()
        os.chdir(self.work / folder)
        try:
            rc, _, err = self.cli("goal", "open", "weekly report with charts")
        finally:
            os.chdir(cwd)
        self.assertEqual(rc, 0, err)
        return rg.latest(self.conn)[0]

    def test_a_new_member_once_and_one_with_a_part_never(self):
        g = self.opened()
        now = g["began"] + 60
        with mock.patch("fornixdb.proactive.WRITE_CMD") as w:
            w.get.return_value = "CMD"
            line = self.note(now=now)
        self.assertIn(f"photo-sorter has no part yet in your open goal {rg.handle(g['uid'])}", line)
        self.assertTrue(line.isascii())
        self.assertLessEqual(estimate_tokens(line), 100)
        self.assertIsNone(self.note(now=now + 1))
        rc, _, err = self.cli(*shlex.split(line.split("`")[1])[2:])
        self.assertEqual(rc, 0, err)
        self.assertEqual([p["name"] for p in rg.parts(self.conn, g["uid"])], ["photo-sorter"])
        self.cli("record", "chart-maker", "draw", "--outcome", "done")
        self.assertIsNone(self.note("chart-maker", now=now + 2))

    def test_one_in_use_is_silent(self):
        g = self.opened()
        self.cli("start", "photo-sorter", "sort")
        self.assertIsNone(self.note(now=g["began"] + 60))

    def test_the_sender_is_a_member_itself(self):
        self.member("ops-desk", "ops")
        self.up("ops", SID, T)
        g = self.opened("ops")
        self.assertTrue(g["by_uid"])
        self.assertIn("no part yet", self.note(folder="ops", now=g["began"] + 60))
        self.assertIsNone(self.note("ops-desk", folder="ops", now=g["began"] + 60))


class Silent(MessageCase):
    def quiet(self, *a, **kw):
        self.assertIsNone(self.note(*a, **kw), (a, kw))

    def test_what_is_no_message_to_a_member(self):
        self.member("not-yet", "notes", admit=False)
        self.member("gone", "ops")
        cap.retire(self.conn, "gone", by="owner")
        for to in ("uds:/tmp/x.sock", "bridge:session_01", "main", "", "nobody", "not-yet",
                   "gone", "???"):
            self.quiet(to)
        for kw in ({"tool_name": "Bash"}, {"agent_id": "a1"}, {"session_id": None},
                   {"hook_event_name": "PreToolUse"},
                   {"tool_response": {"success": False}}, {"tool_response": "sent"},
                   {"tool_response": None}, {"tool_input": {"to": "photo-sorter", "message": ""}},
                   {"tool_input": None}):
            self.quiet(**kw)
        self.assertEqual(self.errors(), [])
        self.assertTrue(self.note(tool_response='{"success": true}'))

    def test_twins_and_a_name_two_sessions_have(self):
        for n in ("photo-sorter", "chart-maker"):
            cap.set_fields(self.conn, n, by="owner", owner=True, super="desk")
        self.quiet("desk")
        for f, s in (("photos", "s1"), ("report", "s2")):
            self.up(f, s, T)
            self.session_file(s, "window")
        self.quiet("window")

    def test_the_switches(self):
        for key, off, on in (("registry_pointer", "off", "on"), ("ingest_mode", "explicit", "both"),
                             ("frozen", "on", "off")):
            set_config(self.store, key, off)
            self.quiet()
            self.conn.execute("UPDATE meta SET value = ? WHERE key = ?", (on, key))
            self.conn.commit()
        with mock.patch("fornixdb.remote.remote_config", return_value=object()):
            self.quiet()
        self.assertTrue(self.note())

    def test_a_reply_and_someone_elses_request(self):
        ask = {"type": "user", "turnOrigin": "human", "origin": {"kind": "human"},
               "message": {"role": "user", "content": "do it"}}
        peer = {"type": "user", "turnOrigin": "peer", "origin": {"kind": "peer", "name": "other"},
                "message": {"role": "user", "content": "please"}}
        task = {"type": "user", "turnOrigin": "task_notification",
                "origin": {"kind": "task-notification"}, "message": {"content": "finished"}}
        helper = {"type": "user", "origin": {"kind": "peer", "senderTaskId": "a1"},
                  "message": {"content": "a subagent's report"}}
        result = {"type": "user", "message": {"content": [{"type": "tool_result"}]}}
        text = '<cross-session-message from="uds:x" from-name="Photo-Sorter">hi'
        wrote = {"type": "attachment", "attachment": {"type": "queued_command", "prompt": text}}
        began = {"type": "user", "origin": {"kind": "peer"}, "message": {"content": text}}
        quoted = [{"type": "user", "message": {"content": [{"type": "tool_result",
                                                            "content": text}]}},
                  {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}]
        self.quiet(transcript_path=self.transcript(ask, peer, result))
        self.quiet(transcript_path=self.transcript(peer, task, helper, result))
        self.quiet(transcript_path=self.transcript(wrote, ask, result))
        self.quiet(transcript_path=self.transcript(began, ask, result))
        self.assertTrue(self.note(transcript_path=self.transcript(peer, ask, task, helper, result,
                                                                  *quoted)))

    def test_an_unreadable_transcript_does_not_stop_it(self):
        p = Path(self.dir.name) / "bad.jsonl"
        p.write_bytes(b'\xff\xfe "user"\n[1, "user"]\n')
        self.assertTrue(self.note(transcript_path=str(p)))
        self.assertTrue(self.note(transcript_path="/no/such/file", now=T + 25 * HOUR))
        self.assertEqual(self.errors(), [])

    def test_no_registry(self):
        empty = Path(self.dir.name) / "empty.db"
        self.assertIsNone(msg.note(self.payload(), empty, T))

    def test_trouble_is_one_row_in_the_log(self):
        held = sqlite3.connect(self.path)
        held.execute("BEGIN IMMEDIATE")
        try:
            self.quiet()
        finally:
            held.rollback()
            held.close()
        with mock.patch.object(cap, "open_registry", side_effect=OSError("broken")):
            self.quiet()
        self.assertEqual(len(self.errors()), 2)
        self.assertTrue(self.note())

    def test_the_registry_is_left_as_it_was(self):
        def rows():
            return {t: [tuple(r) for r in self.conn.execute(f"SELECT * FROM {t}")]
                    for (t,) in self.conn.execute("SELECT name FROM sqlite_master WHERE "
                                                  "type = 'table' AND name LIKE 'reg_%'").fetchall()}
        before = rows()
        self.assertTrue(self.note())
        self.assertEqual(rows(), before)


class Hooks(MessageCase):
    def run_main(self, module, payload):
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                redirect_stdout(out):
            self.assertEqual(module.main(["--db", str(self.path)]), 0)
        return out.getvalue()

    def test_both_hooks_give_it_at_the_default_level(self):
        for module, sid in ((msg, "s1"), (cadence, "s2")):
            out = json.loads(self.run_main(module, self.payload(session_id=sid)))
            h = out["hookSpecificOutput"]
            self.assertEqual(h["hookEventName"], "PostToolUse")
            self.assertIn("photo-sorter is a member", h["additionalContext"])
            self.assertEqual(self.run_main(module, self.payload(session_id=sid)), "")
            self.assertEqual(self.run_main(module, self.payload(session_id=sid,
                                                                tool_name="Bash")), "")

    def test_beside_a_pulse(self):
        with mock.patch.object(cadence, "pulse_block", return_value="A MEMORY"):
            out = json.loads(self.run_main(cadence, self.payload()))
        said = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("is a member", said)
        self.assertTrue(said.endswith("\n\nA MEMORY"))

    def test_input_that_is_no_payload(self):
        self.assertEqual(self.run_main(msg, [1]), "")

    def test_doctor_says_how_to_wire_it(self):
        f = Path(self.dir.name) / "settings.json"

        def row(text):
            f.write_text(text)
            return [r for r in doctor.diagnose(self.store, host_paths=[str(f)])
                    if "registry me" in r["msg"]]
        (r,) = row("{}")
        self.assertEqual(r["level"], "info")
        entry = json.loads(r["msg"][r["msg"].index('{"matcher"'):])
        self.assertIn("claude_code_message --db", entry["hooks"][0]["command"])
        for m in doctor.MESSAGE_HOOKS:
            self.assertEqual(row(m)[0]["level"], "ok")
        for n in ("photo-sorter", "chart-maker"):
            cap.retire(self.conn, n, by="owner")
        self.assertEqual(row("{}"), [])
