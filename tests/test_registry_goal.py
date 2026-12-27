"""Loop 3 of the capability registry: a goal, who had a part in it, and how it
went. FornixDB keeps the account; it judges nothing and picks nobody."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import os
import sqlite3
import threading
from unittest import mock

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import capability as cap
from fornixdb import registry_goal as rg
from fornixdb import registry_run as rr
from test_registry_run import RunCase, T

HOUR = 3600


class GoalCase(RunCase):
    def setUp(self):
        super().setUp()
        for n in ("photo-sorter", "chart-maker"):
            self.member(n, "photos" if n == "photo-sorter" else "report")

    def open(self, goal="weekly report with charts", by="agent a", at=T, **kw):
        return rg.open_goal(self.conn, goal, by=by, now=at, **kw)

    def say(self, g, res, by="agent a", at=T + 60, **kw):
        return rg.verdict(self.conn, g["uid"], res, by=by, now=at, **kw)

    def outcomes(self, g):
        return [(p["name"], p["outcome"]) for p in rg.parts(self.conn, g["uid"])]


class Migration(RunCase):
    def loop2(self):
        """The registry as 1.26 left it: no goal table, no goal columns."""
        self.member("tx", "notes")
        cap.record(self.conn, "tx", "done", "sort the notes", by="a")
        rr.use(self.conn, "tx", by="a", why="notes")
        self.conn.execute("DROP TABLE reg_goal")
        for t in ("reg_record", "reg_use"):
            self.conn.execute(f"ALTER TABLE {t} DROP COLUMN goal")
        self.conn.commit()

    def test_a_loop_2_registry_keeps_every_row(self):
        self.loop2()
        for _ in range(2):                              # the second changes nothing
            cap.ensure(self.conn)
            self.assertTrue(cap._upgraded(self.conn))
            self.assertEqual([(r["outcome"], r["request"]) for r in
                              cap.records(self.conn, "tx")], [("done", "sort the notes")])
            self.assertEqual(self.conn.execute("SELECT why, goal FROM reg_use").fetchall()[0][:],
                             ("notes", None))
        self.assertEqual(rg.latest(self.conn), [])

    def test_four_connections_at_once(self):
        self.loop2()
        errors, gate = [], threading.Barrier(4)

        def go():
            c = sqlite3.connect(self.path, timeout=20)
            c.row_factory = sqlite3.Row
            try:
                gate.wait()
                cap.ensure(c)
            except Exception as e:
                errors.append(e)
            finally:
                c.close()
        ts = [threading.Thread(target=go) for _ in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errors, [])
        self.assertTrue(cap._upgraded(self.conn))


class OpenAndClose(GoalCase):
    def test_one_open_goal_per_arranger(self):
        g = self.open()
        with self.assertRaises(cap.RegistryError) as e:
            self.open("another", at=T + 5)
        self.assertIn(rg.handle(g["uid"]), str(e.exception))
        self.assertIn("closes it", str(e.exception))
        self.open("another", by="agent b")              # someone else's is their own
        self.say(g, "done")
        self.open("another", at=T + 90)
        self.assertEqual(len(rg.latest(self.conn)), 3)

    def test_sent_twice_is_one_goal(self):
        g = self.open(uid="a" * 32)
        self.assertEqual(self.open(uid="a" * 32)["uid"], g["uid"])
        self.assertEqual(len(rg.latest(self.conn)), 1)

    def test_only_the_arrangers_verdict_closes(self):
        g = self.open()
        self.assertIsNone(self.say(g, "wrong", by="agent b")["closed"])
        g = self.say(g, "done", check="opened the PDF", at=T + 60)
        self.assertEqual(g["closed"], T + 60)
        # a later word of its own is kept beside the first; the close stays
        g = self.say(g, "failed", at=T + 600)
        self.assertEqual((g["closed"], [v["result"] for v in g["verdicts"]]),
                         (T + 60, ["wrong", "done", "failed"]))

    def test_an_arranger_with_a_new_session_still_has_its_goal(self):
        uid = cap.get(self.conn, "chart-maker")["uid"]
        g = self.open(by="session 1", by_uid=uid)
        self.assertEqual(rg.current(self.conn, by="session 2", by_uid=uid, now=T)["uid"],
                         g["uid"])
        self.assertIsNone(rg.current(self.conn, by="session 1", now=T))
        self.assertTrue(rg.verdict(self.conn, g["uid"], "done", by="session 2",
                                   by_uid=uid)["closed"])

    def test_others_never_crowd_out_the_arranger_or_the_owner(self):
        g = self.open()
        for n in range(rg.VERDICTS_MAX):
            self.say(g, "wrong", by=f"agent {n}")
        with self.assertRaises(cap.RegistryError):
            self.say(g, "wrong", by="agent 9")
        g = self.say(g, "done")
        self.assertTrue(g["closed"])
        self.open("the next one", at=T + 70)
        self.assertEqual(rg.result(self.say(g, "partly", by="owner", owner=True)), "partly")

    def test_one_writer_has_few_verdicts(self):
        g = self.open()
        for by, owner, most in (("agent b", False, rg.VERDICTS_EACH),
                                ("agent a", False, rg.VERDICTS_OWN),
                                ("owner", True, rg.VERDICTS_OWN)):
            for n in range(most):
                self.say(g, "done", by=by, owner=owner, note=str(n))
            with self.assertRaises(cap.RegistryError):
                self.say(g, "done", by=by, owner=owner, note="more")

    def test_nothing_said_before_stops_the_arrangers_close(self):
        uid = cap.get(self.conn, "chart-maker")["uid"]
        g = self.open(by="r", by_uid=uid)
        self.assertIsNone(self.say(g, "done", by="r")["closed"])     # another "r"
        self.assertTrue(self.say(g, "done", by="r", by_uid=uid)["closed"])
        # the owner's words from another computer use up none of its own close
        g = self.open("the next one", by="owner [laptop]")
        for n in range(rg.VERDICTS_OWN):
            self.assertIsNone(self.say(g, "partly", by="owner [desktop]", owner=True,
                                       note=str(n))["closed"])
        self.assertTrue(self.say(g, "done", by="owner [laptop]", owner=True)["closed"])

    def test_the_same_verdict_twice_is_one(self):
        g = self.open()
        self.say(g, "done", note="x")
        self.assertEqual(len(self.say(g, "done", note="x", at=T + 90)["verdicts"]), 1)

    def test_a_handle_that_fits_two_is_refused(self):
        self.open(uid="ab" * 16)
        self.open(uid="ab" * 15 + "cd", by="agent b")
        with self.assertRaises(cap.RegistryError) as e:
            rg.find_handle(self.conn, "gababa")
        self.assertIn("fits 2 goals", str(e.exception))

    def test_what_counts_as_work_under_it(self):
        g = self.open()
        later = T + 20 * HOUR
        with mock.patch("time.time", return_value=later):
            cap.record(self.conn, "photo-sorter", "done", "sort", by="agent a", goal=g["uid"])
        self.assertEqual(rg.get(self.conn, g["uid"])["touched"], later)
        self.assertEqual(self.say(g, "partly", by="agent b", at=later + 5)["touched"], later + 5)
        # one left open is not brought back by work or by another's word
        rr.use(self.conn, "photo-sorter", by="agent a", goal=g["uid"], now=later + 30 * HOUR)
        g = self.say(g, "partly", by="agent c", at=later + 30 * HOUR)
        self.assertEqual(rg.state(g, later + 30 * HOUR), "left open")
        self.assertEqual([x for x in cap.map_lines(self.conn, now=later + 30 * HOUR)
                          if "Goals being" in x], [])

    def test_bad_words_change_nothing(self):
        g = self.open()
        for bad in ("great", ""):
            with self.assertRaises(cap.RegistryError):
                self.say(g, bad)
        with self.assertRaises(cap.RegistryError):
            self.open("  ", by="agent b")
        with self.assertRaises(cap.RegistryError):
            rg.find_handle(self.conn, "g00000")
        self.assertEqual(rg.find_handle(self.conn, rg.handle(g["uid"]))["uid"], g["uid"])
        self.assertEqual(rg.get(self.conn, g["uid"])["verdicts"], [])

    def test_left_open_after_a_day(self):
        g = self.open()
        self.assertEqual(rg.state(g, T + 23 * HOUR), "open")
        self.assertEqual(rg.state(g, T + 25 * HOUR), "left open")
        self.assertIsNone(rg.result(g))
        # it takes no new part, and its arranger can still close it
        self.assertIsNone(rg.current(self.conn, by="agent a", now=T + 25 * HOUR))
        self.assertEqual(rg.mine(self.conn, by="agent a")["uid"], g["uid"])
        self.assertEqual(rg.state(self.say(g, "dropped", at=T + 26 * HOUR)), "closed")

    def test_work_under_it_keeps_it_open(self):
        g = self.open()
        rr.use(self.conn, "photo-sorter", by="agent a", goal=g["uid"], now=T + 20 * HOUR)
        self.assertEqual(rg.state(rg.get(self.conn, g["uid"]), T + 30 * HOUR), "open")


class Parts(GoalCase):
    def test_a_member_nobody_spoke_of_took_part(self):
        g = self.open()
        rr.use(self.conn, "photo-sorter", by="agent a", why="sort the batch", goal=g["uid"])
        rr.use(self.conn, "chart-maker", by="agent a", why="draw charts", goal=g["uid"])
        rr.release(self.conn, "chart-maker", by="agent a")          # no outcome given
        cap.record(self.conn, "photo-sorter", "partly", "sort the batch", by="agent a",
                   note="skipped 12", goal=g["uid"])
        self.say(g, "done", at=T + 60)
        self.assertEqual(sorted(self.outcomes(g)),
                         [("chart-maker", "took-part"), ("photo-sorter", "partly")])
        text = "\n".join(rg.case_lines(self.conn, rg.get(self.conn, g["uid"])))
        self.assertIn("photo-sorter (sort the batch: partly, skipped 12)", text)
        self.assertIn("chart-maker (draw charts)", text)

    def test_a_later_outcome_takes_the_place_of_took_part(self):
        g = self.open()
        rr.use(self.conn, "photo-sorter", by="agent a", why="sort", goal=g["uid"])
        self.say(g, "done")
        cap.record(self.conn, "photo-sorter", "failed", "sort", by="agent a", goal=g["uid"])
        self.assertEqual(self.outcomes(g), [("photo-sorter", "failed")])

    def test_a_use_asked_for_again_leaves_a_goal_that_is_over(self):
        for over in ("closed", "left open"):
            g = self.open(over)
            rr.use(self.conn, "photo-sorter", by="agent a", why="sort", goal=g["uid"], now=T)
            at = T + 30 * HOUR
            if over == "closed":
                g = self.say(g, "done")
                self.assertEqual(rr.outcome_change(self.conn, "photo-sorter", "done",
                                                   by="agent a")["goal"], g["uid"])
                at = T + 90
            rr.use(self.conn, "photo-sorter", by="agent a", why="holiday photos", now=at)
            self.assertIsNone(rr.outcome_change(self.conn, "photo-sorter", "failed",
                                                by="agent a")["goal"], over)

    def test_a_renewed_use_joins_the_goal_opened_since(self):
        rr.use(self.conn, "photo-sorter", by="agent a", why="sort", now=T)
        g = self.open()
        rr.use(self.conn, "photo-sorter", by="agent a", goal=g["uid"], now=T + 5)
        self.assertEqual(self.conn.execute("SELECT goal FROM reg_use").fetchone()[0], g["uid"])
        # asked for again with no word of the goal, it stays in it while it is open
        rr.use(self.conn, "photo-sorter", by="agent a", now=T + 6)
        self.assertEqual(self.conn.execute("SELECT goal FROM reg_use").fetchone()[0], g["uid"])

    def test_a_late_outcome_goes_to_its_own_goal_while_another_is_open(self):
        g = self.open()
        rr.use(self.conn, "photo-sorter", by="agent a", why="sort", goal=g["uid"], now=T)
        self.say(g, "done")
        new = self.open("another", at=T + 90)
        self.assertEqual(rr.outcome_change(self.conn, "photo-sorter", "failed", by="agent a",
                                           goal=new["uid"])["goal"], g["uid"])

    def test_took_part_says_the_latest_reason(self):
        g = self.open()
        rr.use(self.conn, "photo-sorter", by="agent a", why="zebra", goal=g["uid"], now=T)
        rr.release(self.conn, "photo-sorter", by="agent a", now=T + 1)
        rr.use(self.conn, "photo-sorter", by="agent a", why="apple", goal=g["uid"], now=T + 2)
        self.say(g, "done")
        self.assertEqual([p["request"] for p in rg.parts(self.conn, g["uid"])], ["apple"])

    def test_one_member_is_named_once(self):
        with self.assertRaises(cap.RegistryError):
            rg.closed_goal(self.conn, "x", "done", [("photo-sorter", None)] * 2, by="a")
        self.assertEqual(rg.latest(self.conn), [])

    def test_a_use_outside_the_goal_is_no_part(self):
        rr.use(self.conn, "photo-sorter", by="agent a", why="something else")
        g = self.open()
        self.say(g, "done")
        self.assertEqual(self.outcomes(g), [])

    def test_a_decline_is_shown_as_one(self):
        g = self.open()
        cap.record(self.conn, "photo-sorter", "declined", "sort", by="agent a",
                   note="too hot", goal=g["uid"])
        self.assertIn("photo-sorter (sort: declined, too hot)",
                      "\n".join(rg.case_lines(self.conn, g)))

    def test_one_line_form(self):
        cap.add(self.conn, "resizer", purpose="resizes pictures", kind="program", by="t")
        cap.add(self.conn, "sam", purpose="approves the report", kind="person", by="t")
        g = rg.closed_goal(self.conn, "monthly report", "done",
                           rg.with_parts(["resizer=make thumbnails", "sam"]),
                           by="agent a", check="opened it")
        self.assertEqual(rg.result(g), "done")
        text = "\n".join(rg.case_lines(self.conn, g))
        self.assertIn("resizer [not admitted] (make thumbnails), sam [not admitted]", text)
        self.assertIn("done, says agent a (checked: opened it)", text)

    def test_a_goal_recorded_after_the_fact_says_another_is_still_open(self):
        g = self.open()
        done = rg.closed_goal(self.conn, "monthly report", "done",
                              rg.with_parts(["photo-sorter=sort"]), by=g["by"])
        def text(by):
            return "\n".join(rg.said_lines(self.conn, done, by=by, by_uid=None, here=None))
        self.assertIn(f"your goal {rg.handle(g['uid'])}", text(g["by"]))
        self.assertIn("is still open", text(g["by"]))
        self.assertNotIn("still open", text("somebody else"))
        self.say(g, "done")
        self.assertNotIn("still open", text(g["by"]))

    def test_one_unknown_name_refuses_the_whole(self):
        with self.assertRaises(cap.RegistryError) as e:
            rg.closed_goal(self.conn, "monthly report", "done",
                           rg.with_parts(["photo-sorter", "nobody-here"]), by="agent a")
        self.assertIn("nobody-here", str(e.exception))
        self.assertEqual(rg.latest(self.conn), [])
        self.assertEqual(cap.records(self.conn, "photo-sorter"), [])

    def test_retired_and_newer_model_are_said(self):
        g = self.open()
        cap.record(self.conn, "photo-sorter", "done", "sort", by="agent a", goal=g["uid"])
        cap.set_fields(self.conn, "photo-sorter", by="t", model_version="2")
        self.assertIn("photo-sorter [earlier model]", "\n".join(rg.case_lines(self.conn, g)))
        cap.retire(self.conn, "photo-sorter")
        self.assertIn("photo-sorter [retired]", "\n".join(rg.case_lines(self.conn, g)))


class Results(GoalCase):
    def test_agree_dispute_and_the_owners_word(self):
        g = self.say(self.open(), "done")
        self.assertEqual(rg.result(g), "done")
        self.assertTrue(rg.only_its_own_word(g))
        g = self.say(g, "wrong", by="agent b", note="two axes swapped", at=T + 3 * 86400)
        self.assertEqual(rg.result(g), "disputed")
        self.assertFalse(rg.only_its_own_word(g))
        self.assertIn("wrong, says agent b 2 days later: two axes swapped",
                      "\n".join(rg.case_lines(self.conn, g)))
        g = self.say(g, "partly", by="owner", owner=True)
        self.assertEqual(rg.result(g), "partly")

    def test_the_owners_latest_word_counts_and_who_alone_judged(self):
        g = self.say(self.open(), "done")
        self.say(g, "wrong", by="owner", owner=True)
        g = self.say(g, "partly", by="owner", owner=True, at=T + 90)
        self.assertEqual(rg.result(g), "partly")
        g = self.open("another", by="agent b")
        self.say(g, "partly", by="agent b")
        g = self.say(g, "done", by="agent b", at=T + 90)
        self.assertTrue(rg.only_its_own_word(g))        # two verdicts, one judge
        g = self.open("a third", by="agent c")
        self.assertFalse(rg.only_its_own_word(self.say(g, "wrong", by="agent b")))

    def test_a_name_that_gained_its_computer_does_not_dispute_itself(self):
        g = self.say(self.open(), "done")
        g["verdicts"][0]["by"] = "agent a [laptop]"             # as a fetch leaves it
        g["verdicts"].append({"result": "wrong", "by": "agent a", "at": T, "arranger": True})
        self.assertEqual(rg.result(g), "wrong")

    def test_a_writer_who_changes_its_mind_does_not_dispute_itself(self):
        g = self.say(self.open(), "done")
        g = self.say(g, "failed", at=T + 90)
        self.assertEqual(rg.result(g), "failed")


class CommandLine(GoalCase):
    def run_as(self, who, *words, **kw):
        return self.cli("--by", who, *words, **kw)

    def test_the_whole_way(self):
        for n in ("photo-sorter", "chart-maker"):
            cap.set_fields(self.conn, n, by="owner", owner=True, run="on-demand")
        rc, out, _ = self.run_as("report", "goal", "weekly report with charts")
        self.assertEqual(rc, 0)
        self.assertIn("you are arranging it", out)
        g = rg.latest(self.conn)[0]
        h = rg.handle(g["uid"])
        self.assertIn(f"part of your goal {h}",
                      self.run_as("report", "start", "photo-sorter", "sort the batch")[1])
        self.assertIn(f"recorded for chart-maker: done; part of your goal {h}",
                      self.run_as("report", "record", "chart-maker", "draw charts",
                                  "--outcome", "done")[1])
        self.assertIn('report: "weekly report with charts" with chart-maker, photo-sorter',
                      self.cli("map")[1])
        self.assertIn("your goal, not closed yet", self.run_as("report", "here")[1])
        self.assertNotIn("your goal", self.run_as("other", "here")[1])
        self.assertIn(f"; recorded: partly; part of your goal {h}.",
                      self.run_as("report", "release", "photo-sorter", "partly", "12 left")[1])
        rc, out, _ = self.run_as("report", "goal", "partly", "sent, 12 missing", "--check",
                                 "opened it")
        self.assertEqual(rc, 0)
        self.assertIn("chart-maker (draw charts: done)", out)
        self.assertIn("photo-sorter (sort the batch: partly, 12 left)", out)
        self.assertIn("partly, says report (checked: opened it): sent, 12 missing", out)
        self.assertNotIn("Goals being worked on", self.cli("map")[1])
        self.assertIn('for "weekly report with charts" (partly)',
                      self.cli("show", "chart-maker")[1])

    def test_a_close_says_what_is_still_held(self):
        self.run_as("report", "goal", "weekly report")
        self.run_as("report", "start", "photo-sorter", "sort")
        out = self.run_as("report", "goal", "done")[1]
        self.assertIn("you still use photo-sorter", out)
        self.assertIsNone(self.conn.execute("SELECT ended FROM reg_use").fetchone()[0])
        # its outcome, said after the close, still belongs to that goal
        self.run_as("report", "release", "photo-sorter", "failed")
        self.assertEqual(self.outcomes(rg.latest(self.conn)[0]), [("photo-sorter", "failed")])

    def test_without_a_goal_nothing_is_filed(self):
        out = self.run_as("report", "start", "photo-sorter", "sort")[1]
        self.assertIn('registry goal open "GOAL"', out)
        self.run_as("report", "release", "photo-sorter", "done")
        self.assertIsNone(self.conn.execute("SELECT goal FROM reg_record").fetchone()[0])

    def test_open_show_and_list(self):
        self.run_as("report", "goal", "open", "done by friday")
        g = rg.latest(self.conn)[0]
        h = rg.handle(g["uid"])
        self.assertEqual((g["goal"], g["closed"]), ("done by friday", None))
        for words in (["show"], ["list"]):
            self.assertEqual(self.run_as("report", "goal", *words)[1],
                             self.run_as("report", "goal")[1])
        self.assertEqual(self.run_as("other", "goal", "show", h)[1],
                         self.run_as("other", "goal", h)[1])
        for bad in (["show", "the", "charts"], ["show", "charts"], ["open"],
                    ["open", "x", "--check", "y"]):
            rc, _, err = self.run_as("other", "goal", *bad)
            self.assertEqual(rc, 2, bad)
        self.assertEqual(len(rg.latest(self.conn)), 1)
        self.run_as("other", "goal", "open", h)             # even a handle is only its text
        self.run_as("third", "goal", "open the door")       # bare text still opens
        self.assertEqual({x["goal"] for x in rg.latest(self.conn)},
                         {"done by friday", h, "open the door"})

    def test_reading_is_no_write(self):
        from fornixdb.cli import _registry_writes as w
        for words in ([], ["show"], ["show", "g3f9c1"], ["list"], ["g3f9c1"]):
            self.assertFalse(w("goal", words), words)
        for words in (["open", "x"], ["x"], ["done"], ["list", "x"]):
            self.assertTrue(w("goal", words), words)

    def test_after_the_fact_in_one_line(self):
        rc, out, err = self.run_as("report", "goal", "done", "monthly report", "--with",
                                   "photo-sorter=sort the batch", "--with", "chart-maker")
        self.assertEqual(rc, 0, err)
        self.assertIn("photo-sorter (sort the batch), chart-maker", out)
        rc, _, err = self.run_as("report", "goal", "done", "x", "--with", "nobody-here")
        self.assertEqual(rc, 2)
        self.assertIn("nobody-here", err)
        self.assertEqual(len(rg.latest(self.conn)), 1)

    def test_a_result_with_no_goal_open_says_what_to_do(self):
        rc, _, err = self.run_as("report", "goal", "done")
        self.assertEqual(rc, 2)
        self.assertIn("--with NAME", err)

    def test_a_second_opinion_and_the_owners(self):
        self.run_as("report", "goal", "weekly report")
        self.run_as("report", "goal", "done")
        h = rg.handle(rg.latest(self.conn)[0]["uid"])
        self.run_as("chart-maker", "goal", h, "wrong", "axes swapped")
        self.assertEqual(rg.result(rg.latest(self.conn)[0]), "disputed")
        with mock.patch("fornixdb.tasks.session_id", return_value=None):
            rc, _, _ = self.cli("goal", h, "partly", tty=True, answers=["no"])
            self.assertEqual((rc, len(rg.latest(self.conn)[0]["verdicts"])), (1, 2))
            rc, out, _ = self.cli("goal", h, "partly", tty=True, answers=["yes"])
        self.assertEqual(rc, 0)
        self.assertIn("partly, says the owner", out)
        self.assertEqual(rg.result(rg.latest(self.conn)[0]), "partly")
        self.assertIn("checked none of it", self.cli("goal")[1])
        self.assertNotIn("%", self.cli("goal")[1])          # counts and words, never a rate

    def test_the_owners_own_goal_takes_the_owners_starts(self):
        with mock.patch("fornixdb.tasks.session_id", return_value=None):
            self.cli("goal", "weekly report", tty=True)
            out = self.cli("start", "photo-sorter", "sort", tty=True)[1]
            self.assertIn("part of your goal", out)
            out = self.cli("goal", "done", tty=True)[1]
        self.assertIn("done, says owner", out)

    def test_a_verdict_without_its_result_opens_nothing(self):
        self.run_as("report", "goal", "weekly report")
        self.run_as("report", "goal", "done")
        h = rg.handle(rg.latest(self.conn)[0]["uid"])
        for words in ((h, "forgot the result"), ("a new goal", "--outcome", "done"),
                      ("a new goal", "--note", "x"), ("a new goal", "--check", "x")):
            rc, _, err = self.run_as("report", "goal", *words)
            self.assertEqual(rc, 2, words)
            self.assertTrue("how" in err or "as a word" in err, err)
        self.assertEqual(len(rg.latest(self.conn)), 1)
        self.assertEqual(self.run_as("report", "goal", "g12345", "is no goal here")[0], 0)

    def test_an_owners_goal_takes_the_owners_records(self):
        with mock.patch("fornixdb.tasks.session_id", return_value=None):
            self.cli("goal", "weekly report", tty=True)
            self.cli("record", "photo-sorter", "sort", "--outcome", "done", tty=True)
        self.assertEqual(self.outcomes(rg.latest(self.conn)[0]), [("photo-sorter", "done")])

    def test_reading_goals_is_a_read(self):
        from fornixdb.answer_guard import guarded
        from fornixdb.cli import _registry_writes
        for words, reads in (([], True), (["g3f9c1"], True), (["weekly report"], False),
                             (["done"], False), (["g3f9c1", "wrong"], False)):
            self.assertEqual(_registry_writes("goal", words), not reads, words)
            self.assertEqual(guarded("registry", ["goal", *words]), reads, words)

    def test_goal_reads_the_servers_copy_first(self):
        with mock.patch("fornixdb.registry_sync.refresh", return_value="as of then") as r:
            self.assertIn("as of then", self.cli("goal")[1])
        self.assertTrue(r.called)

    def test_goal_lines_are_guarded(self):
        rc, _, err = self.run_as("report", "goal", "use key AKIAIOSFODNN7EXAMPLE")
        self.assertEqual(rc, 2)
        self.assertEqual(rg.latest(self.conn), [])


class PastCases(GoalCase):
    """A lookup shows goals like the need, beside the members it found."""

    def past(self, goal, res, by="agent a", part=None, at=T, **kw):
        return rg.closed_goal(self.conn, goal, res,
                              [("chart-maker", part)], by=by, now=at, **kw)

    def like(self, need, **kw):
        return rg.like(self.conn, need, **kw)

    def text(self, need, **kw):
        return "\n".join(cap.answer_lines(cap.find(self.conn, need, **kw)))

    def test_no_case_adds_no_line(self):
        plain = self.text("photos")
        self.past("weekly report with charts", "done")
        self.open("sort the holiday photos", by="agent b")      # not closed: no case
        self.assertEqual(self.text("photos"), plain)
        self.assertNotIn("Goals like this", self.text("sort the holiday photos"))

    def test_one_shared_word_is_not_a_likeness(self):
        self.past("weekly report with charts", "done")
        self.assertIsNone(self.like("report a broken lamp"))
        self.assertEqual(self.like("weekly report")["count"], 1)
        self.assertEqual(self.like("charts")["count"], 1)       # all the need has
        self.assertIsNone(self.like("report the reports of a lamp"))    # one word, twice

    def test_what_a_part_was_asked_counts_too(self):
        self.past("month end", "done", part="draw six charts of the sales")
        self.assertEqual(self.like("draw the sales charts")["count"], 1)

    def test_the_second_case_is_one_that_went_otherwise(self):
        self.past("weekly report with charts", "done")
        self.past("weekly report with charts and maps", "done", at=T + 10)
        self.past("a report, charts wanted", "failed", at=T + 20)
        got = self.like("weekly report with charts")
        self.assertEqual([g["result"] for g in got["shown"]], ["done", "failed"])
        self.assertEqual(got["count"], 3)
        text = self.text("weekly report with charts")
        self.assertIn("Goals like this before: 3 (2 done, 1 failed; 3 judged only by their "
                      "arranger)", text)
        self.assertNotIn("%", text)
        self.assertIn("examples, not proof", text)

    def test_one_result_is_one_case(self):
        self.past("weekly report with charts", "done")
        self.past("weekly report with charts and maps", "done", at=T + 10)
        self.assertEqual(len(self.like("weekly report with charts")["shown"]), 1)

    def test_disputed_and_the_owners_word_in_the_count(self):
        g = self.past("weekly report with charts", "done")
        self.say(g, "wrong", by="agent b")
        self.assertIn("1 (1 disputed)", self.text("weekly report with charts"))
        self.say(g, "wrong", by="owner", owner=True)
        self.assertIn("1 (1 wrong)", self.text("weekly report with charts"))

    def test_shown_when_no_member_matched(self):
        self.past("translate a poem", "failed")
        text = self.text("translate a poem")
        self.assertIn("nothing listed for that", text)
        self.assertIn("Goals like this before: 1 (1 failed", text)

    def test_limits_are_said_not_to_cover_past_goals(self):
        self.past("weekly report with charts", "done")
        need = "weekly report with charts"
        self.assertIn("limits you asked for were not applied", self.text(need, confirmed=True))
        self.assertNotIn("limits you asked for", self.text(need))

    def test_only_the_newest_are_read(self):
        self.past("weekly report with charts", "failed")
        self.past("sort the holiday photos", "done", at=T + 10)
        with mock.patch.object(rg, "CASES_READ", 1):
            self.assertIsNone(self.like("weekly report with charts"))

    def test_a_short_case_says_what_it_leaves_out(self):
        names = [f"helper-{n}" for n in range(6)]
        for n in names:
            cap.add(self.conn, n, purpose="helps", by="t")
        g = rg.closed_goal(self.conn, "weekly report with charts", "done",
                           [(n, "x" * 150) for n in names], by="agent a", now=T)
        self.say(g, "wrong", by="owner", owner=True, note="axes swapped")
        for n in range(3):
            self.say(g, "partly", by=f"agent {n}")
        text = self.text("weekly report with charts")
        self.assertIn(f"and 2 more with a part, 2 more with a verdict (`registry goal "
                      f"{rg.handle(g['uid'])}`)", text)
        self.assertIn("done, says agent a", text)
        self.assertIn("wrong, says the owner", text)
        self.assertNotIn("x" * 100, text)
        full = "\n".join(rg.case_lines(self.conn, rg.get(self.conn, g["uid"])))
        self.assertIn("helper-5", full)
        self.assertIn("x" * 150, full)

    def test_a_member_kept_down_is_tagged(self):
        self.past("weekly report with charts", "done")
        rr.hold(self.conn, "chart-maker", by="owner", why="broken")
        self.assertIn("chart-maker [stopped on purpose]", self.text("weekly report with charts"))

    def test_meaning_has_its_own_floor_and_never_breaks_a_lookup(self):
        self.past("weekly report with charts", "done")

        class Fake:
            def __init__(self, c):
                self.c = c

            def embed(self, texts):
                return [[1.0, 0.0]] + [[self.c, (1 - self.c ** 2) ** 0.5]] * (len(texts) - 1)

        class Broken:
            def embed(self, texts):
                raise RuntimeError("no model")
        self.assertEqual(self.like("numbers for Friday", embedder=Fake(0.5))["count"], 1)
        self.assertIsNone(self.like("numbers for Friday", embedder=Fake(0.4)))
        self.assertEqual(self.like("weekly report", embedder=Broken())["count"], 1)

    def test_opening_a_goal_shows_past_ones(self):
        self.past("weekly report with charts", "failed")
        rc, out, err = self.cli("--by", "report", "goal", "a weekly report with maps")
        self.assertEqual(rc, 0, err)
        self.assertIn("you are arranging it", out)
        self.assertIn("Goals like this before: 1 (1 failed", out)

    def test_a_registry_that_was_never_upgraded_still_answers(self):
        self.conn.execute("DROP TABLE reg_goal")
        self.assertIsNone(cap.find(self.conn, "report")["cases"])

    def test_eval_bars(self):
        from fornixdb import capability_eval as ev
        r = ev.run_cases(None)
        self.assertTrue(r["passed"], ev.report_cases(r))
        self.assertEqual((r["asked"], len(ev.NO_CASE_NEEDS)), (8, 4))
        self.assertEqual(r["moved"], [])


class Mcp(GoalCase):
    def mcp(self, hosted=False):
        from fornixdb.adapters.mcp_server import FornixMCP
        m = FornixMCP(db_path=self.path, shared=False)
        self.addCleanup(m.store.close)
        if hosted:
            m.origin = {"via": "connector", "client_id": "c", "client": "someone"}
        return m

    def whole_way(self, m):
        do = m.update_provider
        with mock.patch("fornixdb.capability.this_computer", return_value=self.comp):
            said = do(action="goal", request="weekly report with charts")
            self.assertIn("you are arranging it", said)
            g = rg.latest(self.conn, 1)[0]
            h = rg.handle(g["uid"])
            self.assertIn("One at a time", do(action="goal", request="another"))
            self.assertIn(f"part of your goal {h}", do("photo-sorter", "start", note="sort"))
            self.assertEqual(self.conn.execute("SELECT goal FROM reg_use").fetchone()[0],
                             g["uid"])
            self.assertIn(f"recorded for chart-maker: done; part of your goal {h}",
                          do("chart-maker", "record", outcome="done", request="draw charts"))
            self.assertIn("your goal:", do(action="goal"))
            self.assertIn(f"part of your goal {h}",
                          do("photo-sorter", "release", outcome="partly", note="12 left"))
            said = do(action="goal", outcome="partly", note="sent", check="opened it")
            self.assertIn("chart-maker (draw charts: done)", said)
            self.assertIn("photo-sorter (sort: partly, 12 left)", said)
            self.assertIn("(checked: opened it): sent", said)
            self.assertIn("wrong", do(action="goal", goal=h, outcome="wrong", note="axes"))
            self.assertIn("Goals like this before", m.find_provider("weekly report with charts"))
            self.assertIn("checked none of it", m.find_provider(name=h))
        return rg.get(self.conn, g["uid"])

    def test_the_whole_way(self):
        g = self.whole_way(self.mcp())
        self.assertEqual((g["hosted"], len(g["verdicts"])), (0, 2))

    def test_the_whole_way_for_a_hosted_login(self):
        g = self.whole_way(self.mcp(hosted=True))
        self.assertEqual((g["hosted"], g["by_uid"]), (1, None))
        self.assertFalse(any(v.get("owner") for v in g["verdicts"]))

    def test_no_answer_names_a_command(self):
        for hosted in (False, True):
            m = self.mcp(hosted)
            with mock.patch("fornixdb.capability.this_computer", return_value=self.comp):
                def do(**kw):
                    said = m.update_provider(action="goal", **kw)
                    self.assertNotIn("`registry", said, kw)
                    self.assertNotIn("--", said, kw)
                    return said
                do()
                said = do(request="weekly report")
                self.assertIn('action "record"', said)
                self.assertIn('check "how you know"', said)
                m.update_provider("photo-sorter", "start", note="sort")
                for kw in ({}, {"request": "another"}, {"request": " ", "note": "x"},
                           {"goal": "g00000", "outcome": "done"}, {"goal": "g00000"},
                           {"request": "x", "with": ["chart-maker"]},
                           {"request": "x", "outcome": "done", "with": ["nobody-here"]},
                           {"request": "x", "outcome": "done", "with": ["=x"]},
                           {"request": "x", "outcome": "nice"},
                           {"outcome": "done", "note": "sent"}, {"outcome": "done"}):
                    do(**kw)
                m.update_provider("photo-sorter", "release")
        self.assertIn("`registry goal", "\n".join(rg.opened_lines(rg.latest(self.conn)[0])))

    def test_after_the_fact_and_what_is_refused(self):
        m = self.mcp()
        with mock.patch("fornixdb.capability.this_computer", return_value=self.comp):
            said = m.update_provider(action="goal", request="monthly report", outcome="done",
                                     **{"with": ["photo-sorter=sort", "chart-maker"]})
            self.assertIn("photo-sorter (sort), chart-maker", said)
            for bad in ({"request": "x", "outcome": "done", "with": ["nobody-here"]},
                        {"request": "x", "with": ["chart-maker"]},
                        {"outcome": "done"}, {"goal": "g00000", "outcome": "done"},
                        {"request": "x", "wiht": ["chart-maker"]}):
                self.assertTrue(m.update_provider(action="goal", **bad).startswith("registry:"),
                                bad)
            h = rg.handle(rg.latest(self.conn)[0]["uid"])
            self.assertIn("say how it went", m.update_provider(action="goal", goal=h, note="x"))
            self.assertEqual(m.update_provider(action="start"), "registry: start needs a name")
        self.assertEqual(len(rg.latest(self.conn)), 1)
