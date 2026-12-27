"""The brief's "recent sessions" list: bounded to the past, and shared fairly
across projects so one auto-capturing consumer cannot fill it alone."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import unittest
from datetime import datetime, timedelta

from fornixdb.core import MemoryStore
from fornixdb.db import connect
from fornixdb.multistore import multi_brief


def mem_store():
    return MemoryStore(conn=connect(":memory:"))


def ago(hours):
    return (datetime.now() - timedelta(hours=hours)).isoformat()


class TestBriefRecent(unittest.TestCase):
    def setUp(self):
        self.s = mem_store()

    def tearDown(self):
        self.s.close()

    def _epi(self, gist, project, hours):
        return self.s.store(gist, kind="episodic", project=project,
                            event_time=ago(hours))

    def test_future_rows_excluded(self):
        past = self._epi("yesterday's session", "alpha", 24)
        self._epi("reminder scheduled next week", "alpha", -24 * 7)
        ids = [r["id"] for r in self.s.brief()["recent"]]
        self.assertEqual(ids, [past])

    def test_chatty_project_capped_and_counted(self):
        for i in range(20):
            self._epi(f"scan chatter {i}", "busyfeed", i * 0.1)
        quiet = self._epi("real work session", "quietproj", 30)
        b = self.s.brief()
        projects = [r["project"] for r in b["recent"]]
        self.assertEqual(projects.count("busyfeed"), 2)
        self.assertIn(quiet, [r["id"] for r in b["recent"]])
        self.assertEqual(b["recent_folded"], {"busyfeed": 18})
        self.assertNotIn("_rn", b["recent"][0])

    def test_automated_volume_listed_as_count_only(self):
        # A project at machine rate gets its count, not two slots of log lines.
        from fornixdb.core import BRIEF_BULK_PER_WEEK
        for i in range(BRIEF_BULK_PER_WEEK):
            self._epi(f"scan chatter {i}", "busyfeed", i * 0.1)
        quiet = self._epi("real work session", "quietproj", 30)
        b = self.s.brief()
        self.assertEqual([r["id"] for r in b["recent"]], [quiet])
        self.assertEqual(b["recent_folded"], {"busyfeed": BRIEF_BULK_PER_WEEK})

    def test_automated_volume_shown_when_working_in_it(self):
        from fornixdb.core import BRIEF_BULK_PER_WEEK
        for i in range(BRIEF_BULK_PER_WEEK):
            self._epi(f"scan chatter {i}", "BusyFeed", i * 0.1)
        b = self.s.brief(active_project="busyfeed")
        self.assertTrue(any(r["project"] == "BusyFeed" for r in b["recent"]))
        b = self.s.brief(project="busyfeed")
        self.assertEqual(len(b["recent"]), 8)

    def _bare(self, project, hours):
        from fornixdb.core import NO_REQUEST
        return self.s.store(f"Session 2026-01-02 (0 user turns): {NO_REQUEST}",
                            kind="episodic", project=project, event_time=ago(hours),
                            source="claude-code-transcript")

    def test_sessions_without_a_request_come_last(self):
        for i in range(6):
            self._bare("workshop", i * 0.1)
        old = self._epi("the gate was repaired", "workshop", 40)
        other = self._epi("the letter was sent", "office", 50)
        for kw in ({}, {"active_project": "workshop"}, {"project": "workshop"}):
            b = self.s.brief(**kw)
            self.assertEqual(b["recent"][0]["id"], old, kw)
            self.assertNotIn("_bare", b["recent"][0])
        ids = [r["id"] for r in self.s.brief()["recent"]]
        self.assertEqual(ids[:2], [old, other])
        self.assertEqual(len(ids), 3)          # one of them fills the free slot
        merged = multi_brief([("primary", self.s)])["recent"]
        self.assertEqual([r["id"] for r in merged], ids)
        self.assertEqual(self.s.brief()["recent_folded"], {"workshop": 5})

    def test_sessions_without_a_request_are_not_machine_rate(self):
        from fornixdb.core import BRIEF_BULK_PER_WEEK
        for i in range(BRIEF_BULK_PER_WEEK + 5):
            self._bare("workshop", i * 0.1)
        real = self._epi("the gate was repaired", "workshop", 40)
        self.assertEqual(self.s.brief()["recent"][0]["id"], real)

    def test_a_row_without_a_source_does_not_break_the_brief(self):
        i = self._bare("workshop", 1)
        self.s.conn.execute("UPDATE memory SET source = NULL WHERE id = ?", (i,))
        self.assertEqual([r["id"] for r in self.s.brief()["recent"]], [i])

    def test_newest_first_after_cap(self):
        older = self._epi("older work", "quietproj", 10)
        newer = self._epi("newer chatter", "busyfeed", 1)
        ids = [r["id"] for r in self.s.brief()["recent"]]
        self.assertEqual(ids, [newer, older])

    def test_project_filter_is_uncapped(self):
        for i in range(5):
            self._epi(f"scan chatter {i}", "busyfeed", i)
        b = self.s.brief(project="busyfeed")
        self.assertEqual(len(b["recent"]), 5)
        self.assertEqual(b["recent_folded"], {})

    def test_cap_zero_disables(self):
        for i in range(5):
            self._epi(f"scan chatter {i}", "busyfeed", i)
        b = self.s.brief(recent_per_project=0)
        self.assertEqual(len(b["recent"]), 5)
        self.assertEqual(b["recent_folded"], {})

    def test_unlabelled_rows_share_one_bucket(self):
        for i in range(4):
            self._epi(f"untagged {i}", None, i)
        b = self.s.brief()
        self.assertEqual(len(b["recent"]), 2)
        self.assertEqual(b["recent_folded"], {"-": 2})

    def test_multi_brief_merges_folded_counts(self):
        for i in range(4):
            self._epi(f"scan chatter {i}", "busyfeed", i)
        peer = mem_store()
        try:
            for i in range(3):
                peer.store(f"peer chatter {i}", kind="episodic",
                           project="busyfeed", event_time=ago(i))
            b = multi_brief([(None, self.s), ("shared", peer)])
            self.assertEqual(b["recent_folded"], {"busyfeed": 3})
        finally:
            peer.close()


if __name__ == "__main__":
    unittest.main()
