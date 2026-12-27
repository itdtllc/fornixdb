"""Writes that fail, titles that look like ids, undo, scripts and times."""
import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fornixdb import prospective
from fornixdb.adapters.mcp_server import FornixMCP
from fornixdb.core import MemoryStore, _fts_query, _content_terms
from fornixdb.timeparse import parse_due, parse_event, parse_when


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "s.db")
        self.s = MemoryStore(self.path)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.s.close)

    def saved(self, mem_id):
        c = sqlite3.connect(self.path)
        try:
            return c.execute("SELECT count(*) FROM memory WHERE id = ?",
                             (mem_id,)).fetchone()[0] == 1
        finally:
            c.close()


class TestFailedWrite(Base):
    def _locked(self):
        other = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(other.close)
        self.s.conn.execute("PRAGMA busy_timeout = 1000")
        other.execute("BEGIN IMMEDIATE")
        return other

    def test_timeline_survives_a_lock_and_the_next_write_is_saved(self):
        a = self.s.store("first note", embedder=False)
        other = self._locked()
        self.s.record_surfaced([a])                     # skipped, not raised
        with self.assertRaises(sqlite3.OperationalError):
            self.s.conn.execute("UPDATE memory SET salience = 1")
        self.assertFalse(self.s.conn.in_transaction)
        other.execute("ROLLBACK")
        self.assertTrue(self.saved(self.s.store("second note", embedder=False)))

    def test_a_broken_rule_leaves_no_open_write(self):
        a = self.s.store("first note", name="one", embedder=False)
        b = self.s.store("other note", embedder=False)
        for bad in (lambda: self.s.tag(99999, "fruit"),
                    lambda: self.s.link(a, 99999),
                    lambda: self.s.set_name(b, "one")):
            with self.assertRaises(sqlite3.IntegrityError):
                bad()
            self.assertFalse(self.s.conn.in_transaction)
        self.assertTrue(self.saved(self.s.store("third note", embedder=False)))

    def test_someone_elses_transaction_is_left_alone(self):
        with self.assertRaises(sqlite3.IntegrityError):
            with self.s.write_txn() as c:
                c.execute("INSERT INTO topic(name) VALUES ('kept')")
                try:
                    c.execute("INSERT INTO topic(name) VALUES ('kept')")
                except sqlite3.IntegrityError:
                    self.assertTrue(c.in_transaction)
                    raise

    def test_mcp_drops_a_half_done_write(self):
        srv = FornixMCP(db_path=Path(self.path), shared=False)
        self.addCleanup(srv.store.close)

        def broken(note):
            srv.store.conn.execute("INSERT INTO topic(name) VALUES ('x')")
            raise RuntimeError("boom")
        srv.jot = broken
        r = srv.handle({"id": 1, "method": "tools/call",
                        "params": {"name": "jot", "arguments": {"note": "n"}}})
        self.assertTrue(r["result"]["isError"])
        self.assertFalse(srv.store.conn.in_transaction)

    def test_empty_discard_drops_nothing(self):
        self.s.jot("keep me")
        self.assertEqual(self.s.discard_candidates(ids=[]), 0)
        self.assertEqual(len(self.s.candidates()), 1)


class TestDigitNames(Base):
    def test_a_title_of_digits_never_retires_that_number(self):
        for i in range(12):
            self.s.store(f"fact number {i + 1}", name=f"fact-{i + 1}", embedder=False)
        srv = FornixMCP(db_path=Path(self.path), shared=False)
        self.addCleanup(srv.store.close)
        out = srv.remember("12", "Twelve eggs make a dozen.")
        self.assertNotIn("supersedes", out)
        row = self.s.show("fact-12", reinforce=False)
        self.assertEqual((row["id"], row["superseded_time"]), (12, None))
        self.assertIn("supersedes #13", srv.remember("12", "Twelve eggs, still."))

    def test_digit_names_are_found(self):
        self.s.store("the year plan", name="2026", embedder=False)
        self.assertEqual(self.s.show("2026")["gist"], "the year plan")
        self.assertEqual(self.s.show("name:2026")["gist"], "the year plan")
        self.assertIsNone(self.s.show("²"))
        self.assertIsNone(self.s.show("9" * 30))
        with self.assertRaises(ValueError):
            self.s.mark_helpful("²")


class TestSupersedeAndRestore(Base):
    def setUp(self):
        super().setUp()
        self.a = self.s.store("wifi password is old", name="wifi", topics=["home"],
                              embedder=False)
        self.b = self.s.store("wifi password is new", embedder=False)
        self.c = self.s.store("wifi password is newest", embedder=False)

    def test_no_circle_and_no_second_successor(self):
        self.s.supersede(self.a, self.b)
        with self.assertRaises(ValueError):
            self.s.supersede(self.b, self.a)
        with self.assertRaises(ValueError):
            self.s.supersede(self.a, self.c)
        self.s.supersede(self.a, self.b)                # again: no change
        with self.assertRaises(ValueError):
            self.s.supersede(self.c, 999)
        self.assertIn(self.b, [r["id"] for r in self.s.recall("wifi password",
                                                              embedder=False)])

    def test_restore_after_forget(self):
        self.s.conn.execute("UPDATE memory SET helpful_count = 3 WHERE id = ?", (self.a,))
        self.s.conn.commit()
        self.s.tombstone(self.a)
        r = self.s.restore("wifi")
        got = self.s.show("wifi", reinforce=False)
        self.assertEqual((got["id"], got["gist"], got["topics"], got["helpful_count"]),
                         (r["id"], "wifi password is old", ["home"], 3))
        self.assertIsNone(got["superseded_time"])
        self.assertEqual([m["id"] for m in self.s.lineage(self.a)], [r["id"], self.a])
        with self.assertRaises(ValueError):
            self.s.restore(r["id"])                     # live: nothing to undo

    def test_a_restored_reminder_still_goes_off(self):
        i = prospective.remind(self.s, "call the bank", "in 1 hour", urgent=True)["id"]
        self.s.tombstone(i)
        new = self.s.restore(i)["id"]
        self.assertEqual([(r["id"], bool(r["urgent"])) for r in
                          prospective.upcoming(self.s)], [(new, True)])

    def test_restore_after_a_wrong_supersede(self):
        self.s.supersede(self.a, self.b)
        r = self.s.restore(self.a)
        self.assertEqual(r["successor"], self.b)
        for i in (r["id"], self.b):
            self.assertIsNone(self.s.show(i, reinforce=False)["superseded_time"])
        self.assertEqual(self.s.show(self.a)["superseded_by"], self.b)

    def test_current_leaves_forgotten_out(self):
        self.s.tombstone(self.a)
        ids = [r["id"] for r in self.s.timeline("2000", "2100", current=True)]
        self.assertEqual(ids, [self.b, self.c])


class TestScripts(Base):
    def test_words_of_any_script(self):
        for text, q in (("Zoë mag Käsekuchen", "Käsekuchen"),
                        ("Zoë mag Käsekuchen", "Ka\u0308sekuchen"),
                        ("Привет, встреча в Москве", "Москве"),
                        ("会議は 東京 で行います", "東京")):
            i = self.s.store(text, embedder=False)
            self.assertIn(i, [r["id"] for r in self.s.recall(q, embedder=False)], q)
        self.assertEqual(_content_terms("Die Küche in 東京 é x"), ["die", "küche", "東京"])
        self.assertEqual(_fts_query("!!"), '""')


class TestFillerWords(Base):
    def test_a_giant_row_does_not_hide_the_answer(self):
        giant = self.s.store("minutes of everything", "how do i the of and we did "
                             "prune budget tree garden " + "other words here " * 3000,
                             embedder=False)
        answer = self.s.store("prune the apple tree in february", embedder=False)
        ids = [r["id"] for r in self.s.recall("how do i prune the garden apple tree",
                                              embedder=False)]
        self.assertEqual(ids[0], answer)
        self.assertIn(giant, ids)
        # a question of nothing but filler words still searches
        self.assertTrue(self.s.recall("how do i", embedder=False))


class TestTimes(Base):
    def test_offsets_become_local_time(self):
        now = datetime.now().replace(microsecond=0)
        z = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        i = self.s.store("note", event_time=z, embedder=False)
        self.assertEqual(self.s.show(i)["event_time"], now.isoformat())
        i = self.s.store("note", event_time="2026-12-01", embedder=False)
        self.assertEqual(self.s.show(i)["event_time"], "2026-12-01T00:00:00")
        with self.assertRaises(ValueError):
            self.s.store("note", event_time="yesterday 3pm", embedder=False)

    def test_phrases(self):
        now = datetime(2026, 12, 23, 10, 0)
        self.assertEqual(parse_event("yesterday 3pm", now), datetime(2026, 12, 22, 15))
        self.assertEqual(parse_event("last friday at noon", now), datetime(2026, 12, 18, 12))
        self.assertEqual(parse_event("june 5", now), datetime(2026, 6, 5))
        with self.assertRaises(ValueError):
            parse_event("whenever", now)
        soon = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        self.assertIsNone(parse_due(soon).tzinfo)
        self.assertIsNone(parse_when("2026-12-23T10:00:00Z")[0].tzinfo)


if __name__ == "__main__":
    unittest.main()
