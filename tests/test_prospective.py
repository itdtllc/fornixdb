"""Prospective memory — remind / due / upcoming, and parse_due (the future
twin of parse_when). All pure: in-memory store, pinned clock, no scheduler."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import unittest
from datetime import datetime, timedelta

from fornixdb import prospective
from fornixdb.core import MemoryStore
from fornixdb.db import connect
from fornixdb.timeparse import parse_due

NOW = datetime(2026, 7, 10, 12, 0)  # a Friday, noon


class TestParseDue(unittest.TestCase):
    def d(self, text):
        return parse_due(text, now=NOW)

    def test_relative(self):
        self.assertEqual(self.d("in 20 minutes"), NOW + timedelta(minutes=20))
        self.assertEqual(self.d("in an hour"), NOW + timedelta(hours=1))
        self.assertEqual(self.d("in a few minutes"), NOW + timedelta(minutes=3))
        self.assertEqual(self.d("in a couple of hours"), NOW + timedelta(hours=2))
        self.assertEqual(self.d("in half an hour"), NOW + timedelta(minutes=30))
        self.assertEqual(self.d("in 2 days"), NOW + timedelta(days=2))
        self.assertEqual(self.d("in 1 week"), NOW + timedelta(days=7))

    def test_relative_spoken_word_numerals(self):
        # Voice hosts hand over Whisper transcripts, which write small numbers
        # as WORDS — "remind me in five minutes" failed live 2026-07-11 while
        # typed "in 2 minutes" worked.
        self.assertEqual(self.d("in five minutes"), NOW + timedelta(minutes=5))
        self.assertEqual(self.d("in one minute"), NOW + timedelta(minutes=1))
        self.assertEqual(self.d("in twenty minutes"), NOW + timedelta(minutes=20))
        self.assertEqual(self.d("in twenty-five minutes"),
                         NOW + timedelta(minutes=25))
        self.assertEqual(self.d("in twenty five minutes"),
                         NOW + timedelta(minutes=25))
        self.assertEqual(self.d("in two hours"), NOW + timedelta(hours=2))
        self.assertEqual(self.d("in several minutes"), NOW + timedelta(minutes=5))
        # word numerals reach clock times too: "friday at three pm"
        self.assertEqual(self.d("friday at three pm").hour, 15)

    def test_tomorrow_parts(self):
        self.assertEqual(self.d("tomorrow"), datetime(2026, 7, 11, 9))
        self.assertEqual(self.d("tomorrow morning"), datetime(2026, 7, 11, 9))
        self.assertEqual(self.d("tomorrow afternoon"), datetime(2026, 7, 11, 15))
        self.assertEqual(self.d("tomorrow evening"), datetime(2026, 7, 11, 19))
        self.assertEqual(self.d("tomorrow night"), datetime(2026, 7, 11, 19))
        self.assertEqual(self.d("tomorrow at 3pm"), datetime(2026, 7, 11, 15))
        self.assertEqual(self.d("tomorrow at 7:15am"), datetime(2026, 7, 11, 7, 15))

    def test_tonight_and_dayparts_roll_forward(self):
        self.assertEqual(self.d("tonight"), datetime(2026, 7, 10, 19))
        # at noon, "this morning" is gone -> tomorrow morning
        self.assertEqual(self.d("this morning"), datetime(2026, 7, 11, 9))
        self.assertEqual(self.d("this afternoon"), datetime(2026, 7, 10, 15))
        # "tonight" said late in the evening still lands in the future
        late = datetime(2026, 7, 10, 21, 0)
        self.assertEqual(parse_due("tonight", now=late), late + timedelta(hours=1))

    def test_bare_clock_rolls_if_past(self):
        self.assertEqual(self.d("at 3pm"), datetime(2026, 7, 10, 15))
        self.assertEqual(self.d("3pm"), datetime(2026, 7, 10, 15))
        self.assertEqual(self.d("15:30"), datetime(2026, 7, 10, 15, 30))
        self.assertEqual(self.d("at 9am"), datetime(2026, 7, 11, 9))   # past -> tomorrow
        self.assertEqual(self.d("noon"), datetime(2026, 7, 11, 12))    # exactly now -> tomorrow

    def test_weekdays_next_occurrence_never_today(self):
        # NOW is Friday; "friday" means NEXT friday, "monday" the coming one
        self.assertEqual(self.d("friday"), datetime(2026, 7, 17, 9))
        self.assertEqual(self.d("next friday"), datetime(2026, 7, 17, 9))
        self.assertEqual(self.d("monday"), datetime(2026, 7, 13, 9))
        self.assertEqual(self.d("monday at 2pm"), datetime(2026, 7, 13, 14))

    def test_next_week_month_and_dates(self):
        self.assertEqual(self.d("next week"), datetime(2026, 7, 13, 9))  # Monday
        self.assertEqual(self.d("next month"), datetime(2026, 8, 1, 9))
        self.assertEqual(self.d("july 20"), datetime(2026, 7, 20, 9))
        self.assertEqual(self.d("july 20 at 6pm"), datetime(2026, 7, 20, 18))
        # a month-day already past this year -> next year
        self.assertEqual(self.d("january 5"), datetime(2027, 1, 5, 9))
        self.assertEqual(self.d("2026-08-01"), datetime(2026, 8, 1, 9))
        self.assertEqual(self.d("2026-08-01T14:30"), datetime(2026, 8, 1, 14, 30))

    def test_dates_as_people_write_them(self):
        # an ISO date with a spoken clock, and abbreviated months — all
        # rejected until 2026-10-14, when a reminder for "2026-10-28 9am"
        # was refused at the moment it was set
        self.assertEqual(self.d("2026-07-28 9am"), datetime(2026, 7, 28, 9))
        self.assertEqual(self.d("2026-07-28 at 3:30pm"), datetime(2026, 7, 28, 15, 30))
        self.assertEqual(self.d("2026-07-28 at 15:30"), datetime(2026, 7, 28, 15, 30))
        self.assertEqual(self.d("jul 20 at 6pm"), datetime(2026, 7, 20, 18))
        self.assertEqual(self.d("aug. 3"), datetime(2026, 8, 3, 9))
        self.assertEqual(self.d("sept 3 9am"), datetime(2026, 9, 3, 9))
        self.assertEqual(self.d("july 20th"), datetime(2026, 7, 20, 9))
        self.assertEqual(self.d("oct 1, 2026 at 2pm"), datetime(2026, 10, 1, 14))
        self.assertEqual(self.d("jan 5"), datetime(2027, 1, 5, 9))   # rolls

    def test_dated_phrases_in_the_past_are_refused_not_rolled(self):
        # with an explicit year (or an ISO date) the owner named a moment;
        # rolling it a year forward would schedule something nobody asked for
        for text in ("2026-07-01 9am", "july 1, 2026", "jan 5 2026 at 9am"):
            with self.assertRaisesRegex(ValueError, "in the past"):
                self.d(text)

    def test_rejections(self):
        with self.assertRaises(ValueError):
            self.d("whenever")
        with self.assertRaises(ValueError):
            self.d("2026-01-01")            # explicit past timestamp
        with self.assertRaises(ValueError):
            self.d("at 3")                  # bare hour, ambiguous


class TestProspectiveStore(unittest.TestCase):
    def setUp(self):
        self.s = MemoryStore(conn=connect(":memory:"))

    def tearDown(self):
        self.s.close()

    def test_remind_stores_memory_plus_due_row(self):
        r = prospective.remind(self.s, "talk to Joe about his vacation plans", "tomorrow 9am",
                               now=NOW)
        self.assertEqual(r["due"], "2026-07-11T09:00:00")
        row = self.s.conn.execute(
            "SELECT kind, event_time, gist FROM memory WHERE id=?",
            (r["id"],)).fetchone()
        self.assertEqual(row[0], "episodic")
        self.assertEqual(row[1], "2026-07-11T09:00:00")
        self.assertIn("talk to Joe about his vacation plans", row[2])
        p = self.s.conn.execute(
            "SELECT due, delivered_at FROM prospective WHERE memory_id=?",
            (r["id"],)).fetchone()
        self.assertEqual(p[0], "2026-07-11T09:00:00")
        self.assertIsNone(p[1])

    def test_bad_phrase_raises_and_stores_nothing(self):
        with self.assertRaises(ValueError):
            prospective.remind(self.s, "x", "whenever", now=NOW)
        self.assertEqual(self.s.conn.execute(
            "SELECT COUNT(*) FROM memory").fetchone()[0], 0)

    def test_due_fires_exactly_once(self):
        prospective.remind(self.s, "stand up", "in 5 minutes", now=NOW)
        prospective.remind(self.s, "next week thing", "next week", now=NOW)
        self.assertEqual(prospective.due(self.s, now=NOW), [])   # nothing yet
        later = NOW + timedelta(minutes=6)
        rows = prospective.due(self.s, now=later)
        self.assertEqual(len(rows), 1)
        self.assertIn("stand up", rows[0]["gist"])
        # delivered: a second poll is silent
        self.assertEqual(prospective.due(self.s, now=later), [])

    def test_peek_does_not_consume(self):
        prospective.remind(self.s, "stand up", "in 5 minutes", now=NOW)
        later = NOW + timedelta(minutes=6)
        self.assertEqual(len(prospective.due(self.s, now=later,
                                             deliver=False)), 1)
        self.assertEqual(len(prospective.due(self.s, now=later)), 1)

    def test_upcoming_window_and_order(self):
        prospective.remind(self.s, "soonest", "in 2 hours", now=NOW)
        prospective.remind(self.s, "later", "tomorrow morning", now=NOW)
        prospective.remind(self.s, "far", "next week", now=NOW)
        ahead = prospective.upcoming(self.s, now=NOW, within_hours=24)
        self.assertEqual([r["gist"] for r in ahead],
                         ["Reminder: soonest", "Reminder: later"])

    def test_cancelled_reminder_never_fires(self):
        r = prospective.remind(self.s, "obsolete", "in 5 minutes", now=NOW)
        self.s.tombstone(r["id"])
        self.assertEqual(prospective.due(self.s,
                                         now=NOW + timedelta(minutes=6)), [])

    def test_superseded_reminder_never_fires(self):
        r = prospective.remind(self.s, "old time", "in 5 minutes", now=NOW)
        r2 = prospective.remind(self.s, "old time", "in 2 hours", now=NOW)
        self.s.supersede(r["id"], r2["id"])
        rows = prospective.due(self.s, now=NOW + timedelta(minutes=6))
        self.assertEqual(rows, [])                       # old one is tombstoned
        rows = prospective.due(self.s, now=NOW + timedelta(hours=3))
        self.assertEqual(len(rows), 1)                   # new one fires

    def test_reminder_rows_ride_the_timeline(self):
        prospective.remind(self.s, "dentist", "tomorrow 2pm", now=NOW)
        rows = self.s.timeline("2026-07-11T00:00:00", "2026-07-12T00:00:00")
        self.assertTrue(any("dentist" in m["gist"] for m in rows))


class TestUrgentNag(unittest.TestCase):
    """v0.8.6: urgent reminders nag until acknowledged. Pinned clock, no
    waiting — every interval is expressed through `now`."""

    def setUp(self):
        self.s = MemoryStore(conn=connect(":memory:"))
        prospective.remind(self.s, "take the medication", "in 5 minutes",
                           urgent=True, now=NOW)
        self.t0 = NOW + timedelta(minutes=6)   # first moment it is due

    def tearDown(self):
        self.s.close()

    def test_urgent_flag_and_salience(self):
        row = self.s.conn.execute(
            "SELECT p.urgent, m.salience FROM prospective p "
            "JOIN memory m ON m.id = p.memory_id").fetchone()
        self.assertEqual(row[0], 1)
        self.assertEqual(row[1], prospective.URGENT_SALIENCE)

    def test_nag_cycle_interval_and_cap(self):
        r = prospective.due(self.s, now=self.t0)
        self.assertEqual((r[0]["urgent"], r[0]["deliveries"]), (True, 1))
        # within the interval: silent
        self.assertEqual(prospective.due(self.s,
                                         now=self.t0 + timedelta(minutes=4)), [])
        # each elapsed interval re-delivers, counting up
        t = self.t0
        for n in (2, 3, 4, 5, 6):
            t += timedelta(minutes=5)
            r = prospective.due(self.s, now=t)
            self.assertEqual(r[0]["deliveries"], n, f"delivery {n}")
        # cap reached: active nagging stops
        self.assertEqual(prospective.due(self.s,
                                         now=t + timedelta(hours=2)), [])

    def test_ack_closes_the_nag(self):
        prospective.due(self.s, now=self.t0)                  # delivery 1
        self.assertEqual(prospective.ack(self.s, now=self.t0), 1)
        # closed for good — no re-delivery at any later time
        self.assertEqual(prospective.due(self.s,
                                         now=self.t0 + timedelta(hours=5)), [])

    def test_ack_before_any_delivery_is_a_noop(self):
        self.assertEqual(prospective.ack(self.s, now=NOW), 0)
        # still fires when due
        self.assertEqual(len(prospective.due(self.s, now=self.t0)), 1)

    def test_ack_with_nothing_pending_leaves_no_open_transaction(self):
        # Hosts call ack() on EVERY owner turn, almost always matching 0 rows.
        # The UPDATE still opens a write transaction; without an unconditional
        # commit the connection parks the WAL write lock forever and every
        # other connection's writes die with "database is locked" (2026-07-11:
        # killed a local model's camera/senses mid-demo once her host moved to
        # per-thread connections).
        self.assertEqual(prospective.ack(self.s, now=NOW), 0)
        self.assertFalse(self.s.conn.in_transaction,
                         "0-row ack() left a write transaction open")

    def test_ack_ignores_normal_reminders(self):
        prospective.remind(self.s, "check the mail", "in 5 minutes", now=NOW)
        rows = prospective.due(self.s, now=self.t0)           # both fire
        self.assertEqual(len(rows), 2)
        self.assertEqual(prospective.ack(self.s, now=self.t0), 1)  # urgent only

    def test_unacknowledged_reports_and_rearms(self):
        t = self.t0
        prospective.due(self.s, now=t)
        for _ in range(5):
            t += timedelta(minutes=5)
            prospective.due(self.s, now=t)                    # exhaust 6 attempts
        self.assertEqual(prospective.due(self.s, now=t + timedelta(hours=1)), [])
        rows = prospective.unacknowledged(self.s, now=t + timedelta(hours=1))
        self.assertEqual(len(rows), 1)
        self.assertIn("medication", rows[0]["gist"])
        # re-armed: the next heartbeat nags again from attempt 1
        r = prospective.due(self.s, now=t + timedelta(hours=1, minutes=1))
        self.assertEqual(r[0]["deliveries"], 1)

    def test_unacknowledged_empty_while_mid_cycle(self):
        prospective.due(self.s, now=self.t0)                  # only delivery 1
        self.assertEqual(prospective.unacknowledged(self.s, now=self.t0), [])

    def test_nag_dials_read_config(self):
        from fornixdb.multistore import set_config
        set_config(self.s, "nag_interval_minutes", "1")
        set_config(self.s, "nag_max_attempts", "2")
        prospective.due(self.s, now=self.t0)                  # 1
        r = prospective.due(self.s, now=self.t0 + timedelta(minutes=1))
        self.assertEqual(r[0]["deliveries"], 2)               # short interval
        self.assertEqual(prospective.due(self.s,
                                         now=self.t0 + timedelta(minutes=9)), [])

    def test_peek_counts_nothing(self):
        rows = prospective.due(self.s, now=self.t0, deliver=False)
        self.assertEqual(rows[0]["deliveries"], 0)
        self.assertEqual(prospective.due(self.s, now=self.t0)[0]["deliveries"], 1)


class TestV12Migration(unittest.TestCase):
    def test_v11_prospective_table_gains_nag_columns(self):
        # a 0.8.5 store has the three-column prospective table; opening it
        # with 0.8.6 must add the nag columns in place, defaults = non-urgent
        import os
        import sqlite3
        import tempfile

        from fornixdb.db import connect
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            old = sqlite3.connect(path)
            old.executescript(
                "CREATE TABLE prospective ("
                "memory_id INTEGER PRIMARY KEY, due TEXT NOT NULL, "
                "delivered_at TEXT);"
                "INSERT INTO prospective VALUES (1, '2026-07-11T09:00:00', NULL);")
            old.commit()
            old.close()
            conn = connect(path)
            cols = [r[1] for r in conn.execute("PRAGMA table_info(prospective)")]
            self.assertIn("urgent", cols)
            self.assertIn("deliveries", cols)
            self.assertIn("last_delivery", cols)
            row = conn.execute("SELECT urgent, deliveries FROM prospective "
                               "WHERE memory_id=1").fetchone()
            self.assertEqual(tuple(row), (0, 0))    # 0.8.5 rows stay non-urgent
            conn.close()
        finally:
            os.unlink(path)


class TestDueReminderBlock(unittest.TestCase):
    def setUp(self):
        self.s = MemoryStore(conn=connect(":memory:"))

    def tearDown(self):
        self.s.close()

    def test_block_formats_and_consumes(self):
        from fornixdb.proactive import due_reminder_block
        prospective.remind(self.s, "stretch", "in 1 minute", now=NOW)
        # simulate the clock arriving by rewriting due (block uses real now)
        self.s.conn.execute("UPDATE prospective SET due = '2000-01-01T00:00:00'")
        self.s.conn.commit()
        block = due_reminder_block(self.s)
        self.assertIn("stretch", block)
        self.assertIn("DUE", block)
        self.assertIsNone(due_reminder_block(self.s))    # consumed


class TestAuditAndUnresolved(unittest.TestCase):
    """2026-07-25 audit finding: a raw prospective-table read conflates three
    honest meanings of delivered_at IS NULL. audit() derives the truth;
    delivered_unresolved() resurfaces the #611 loss mode (delivered into an
    unrelated session, never followed up)."""

    def setUp(self):
        self.s = MemoryStore(conn=connect(":memory:"))
        # real clock base: supersede() stamps real now_iso(), so pinning a
        # fake NOW here would misorder superseded_time against due
        self.base = datetime.now().replace(microsecond=0)

    def tearDown(self):
        self.s.close()

    def status_of(self, mid, now):
        return {r["id"]: r["status"]
                for r in prospective.audit(self.s, now=now)}[mid]

    def test_audit_statuses(self):
        at = self.base + timedelta(minutes=90)
        sched = prospective.remind(self.s, "future thing", "in 2 hours",
                                   now=self.base)
        supp = prospective.remind(self.s, "suppressed thing", "in 3 hours",
                                  now=self.base)
        closer = self.s.store("suppressed thing finished early",
                              kind="episodic", embedder=False)
        self.s.supersede(supp["id"], closer)
        missed = prospective.remind(self.s, "missed thing", "in 1 hour",
                                    now=self.base)
        deliv = prospective.remind(self.s, "delivered thing", "in 30 minutes",
                                   now=self.base)
        rows = prospective.due(self.s, now=self.base + timedelta(minutes=45))
        self.assertEqual([r["id"] for r in rows], [deliv["id"]])

        self.assertEqual(self.status_of(sched["id"], at), "scheduled")
        self.assertIn("suppressed (superseded by #%d" % closer,
                      self.status_of(supp["id"], at))
        self.assertIn("before due", self.status_of(supp["id"], at))
        self.assertEqual(self.status_of(missed["id"], at), "DUE — undelivered")
        self.assertIn("still open", self.status_of(deliv["id"], at))

        # closing the delivered one flips its status
        done = self.s.store("delivered thing handled", kind="episodic",
                            embedder=False)
        self.s.supersede(deliv["id"], done)
        self.assertIn("closed (superseded by #%d)" % done,
                      self.status_of(deliv["id"], at))

        # a bare forget on the missed one reads as retired, no successor
        self.s.tombstone(missed["id"])
        self.assertIn("retired, no successor", self.status_of(missed["id"], at))

    def test_delivered_unresolved_band(self):
        def delivered_ago(what, days):
            born = self.base - timedelta(days=days)
            r = prospective.remind(self.s, what, "in 1 hour", now=born)
            got = prospective.due(self.s, now=born + timedelta(hours=2))
            assert any(g["id"] == r["id"] for g in got)
            return r

        lost = delivered_ago("lost thing", 3)         # in the band
        fresh = delivered_ago("fresh thing", 0)       # < 24h: owner may be on it
        ancient = delivered_ago("ancient thing", 10)  # > 7d: aged out

        ids = [r["id"] for r in
               prospective.delivered_unresolved(self.s, now=self.base)]
        self.assertEqual(ids, [lost["id"]])
        self.assertNotIn(fresh["id"], ids)
        self.assertNotIn(ancient["id"], ids)

        # the natural closure: a follow-up supersedes the reminder
        done = self.s.store("lost thing handled", kind="episodic",
                            embedder=False)
        self.s.supersede(lost["id"], done)
        self.assertEqual(
            prospective.delivered_unresolved(self.s, now=self.base), [])


if __name__ == "__main__":
    unittest.main()
