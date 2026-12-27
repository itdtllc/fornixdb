"""Operational recall: what a program that uses the store as a repeat fence
needs. A name is a handle that versions (a second write supersedes), topics
filter, `order="recent"` answers "have I done this lately?", and writes and
the brief pick up the project of the directory they run in."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import usefulness_scan as us
from fornixdb.adapters.native_memory import ingest
from fornixdb.context import (known_project_for_cwd, project_for_write,
                              project_named_in_gist)
from fornixdb.core import MemoryStore
from fornixdb.db import connect
from fornixdb.multistore import multi_brief, multi_recall


def mem_store():
    return MemoryStore(conn=connect(":memory:"))


def ago(hours):
    return (datetime.now() - timedelta(hours=hours)).isoformat()


class TestNameSupersedes(unittest.TestCase):
    def setUp(self):
        self.s = mem_store()

    def tearDown(self):
        self.s.close()

    def test_second_write_under_a_name_supersedes_the_first(self):
        a = self.s.store("settled: ITEM at Alpha", kind="episodic", name="h-alpha")
        b = self.s.store("refused: ITEM at Alpha", kind="episodic", name="h-alpha")
        old = self.s.show(a, reinforce=False)
        self.assertEqual(old["superseded_by"], b)
        self.assertIsNone(old["name"])
        self.assertEqual(self.s.show("h-alpha", reinforce=False)["id"], b)
        self.assertEqual([m["id"] for m in self.s.lineage("h-alpha")], [b, a])

    def test_live_recall_sees_only_the_newest_verdict(self):
        self.s.store("settled: ITEM at Alpha", kind="episodic", name="h-alpha")
        b = self.s.store("refused: ITEM at Alpha", kind="episodic", name="h-alpha")
        self.assertEqual([r["id"] for r in self.s.recall("ITEM Alpha")], [b])

    def test_a_retired_holder_just_hands_the_name_on(self):
        a = self.s.store("old fact", name="handle")
        self.s.tombstone(a)
        b = self.s.store("new fact", name="handle")
        self.assertIsNone(self.s.show(a, reinforce=False)["superseded_by"])
        self.assertEqual(self.s.show("handle", reinforce=False)["id"], b)

    def test_unnamed_writes_are_untouched(self):
        a = self.s.store("one")
        b = self.s.store("one")
        self.assertIsNone(self.s.show(a, reinforce=False)["superseded_by"])
        self.assertNotEqual(a, b)


class TestTopicFilters(unittest.TestCase):
    def setUp(self):
        self.s = mem_store()
        self.call = self.s.store("refused: ORDER at Ridgeline", kind="episodic",
                                 project="ops", topics=["order"])
        self.chat = self.s.store("chat covered: ridgeline order refused",
                                 kind="episodic", project="ops",
                                 topics=["log-chat"])

    def tearDown(self):
        self.s.close()

    def test_exclude_topic_drops_the_chat(self):
        ids = [r["id"] for r in self.s.recall(
            "ridgeline", exclude_topics=["log-chat"])]
        self.assertEqual(ids, [self.call])

    def test_topic_keeps_only_carriers(self):
        ids = [r["id"] for r in self.s.recall("ridgeline", topics=["Log-Chat"])]
        self.assertEqual(ids, [self.chat])

    def test_timeline_filters_too(self):
        rows = self.s.timeline("0000", "9999", exclude_topics=["log-chat"])
        self.assertEqual([r["id"] for r in rows], [self.call])
        rows = self.s.timeline("0000", "9999", topics=["order", "log-chat"])
        self.assertEqual(len(rows), 2)


class TestRecentOrder(unittest.TestCase):
    def setUp(self):
        self.s = mem_store()

    def tearDown(self):
        self.s.close()

    def test_newest_match_first_even_when_older_ones_rank_higher(self):
        # the old rows say "refused" twice, so relevance prefers them
        for i in range(12):
            self.s.store(f"refused refused: ORDER at Ridgeline {i}",
                         kind="episodic", event_time=ago(24 * 7 + i))
        fresh = self.s.store("refused: REFUND at Riverside",
                             kind="episodic", event_time=ago(0.15))
        rows = self.s.recall("refused", limit=5, order="recent")
        self.assertEqual(rows[0]["id"], fresh)
        times = [r["event_time"] for r in rows]
        self.assertEqual(times, sorted(times, reverse=True))

    def test_recent_is_still_a_keyword_match(self):
        self.s.store("refused: ITEM at Alpha", kind="episodic", event_time=ago(5))
        self.s.store("unrelated newest row", kind="episodic", event_time=ago(0))
        rows = self.s.recall("refused", order="recent")
        self.assertEqual([r["gist"] for r in rows], ["refused: ITEM at Alpha"])

    def test_bad_order_is_an_error(self):
        with self.assertRaises(ValueError):
            self.s.recall("x", order="newest")

    def test_merge_across_stores_keeps_time_order(self):
        peer = mem_store()
        try:
            old = self.s.store("refused: A", kind="episodic", event_time=ago(48))
            new = peer.store("refused: B", kind="episodic", event_time=ago(1))
            rows = multi_recall([("", self.s), ("peer", peer)], "refused",
                                order="recent")
            self.assertEqual([r["id"] for r in rows], [new, old])
        finally:
            peer.close()


class TestProjectFromCwd(unittest.TestCase):
    def setUp(self):
        self.s = mem_store()
        self.s.store("a fact", project="Widgets")

    def tearDown(self):
        self.s.close()

    def test_known_directory_name_maps_to_its_label(self):
        self.assertEqual(known_project_for_cwd(self.s, "/x/y/widgets"), "Widgets")

    def test_unknown_directory_name_stays_unfiled(self):
        self.assertIsNone(known_project_for_cwd(self.s, "/x/scratchpad"))


class TestProjectForWrite(unittest.TestCase):
    """An agent working on one project often runs the CLI from another directory
    (the memory tool's own install, a host memory folder). The gist names what
    the work was; the directory only says where the shell was."""

    def setUp(self):
        self.s = mem_store()
        for label in ("Widgets", "GardenPlanner", "toolhome"):
            for i in range(5):
                self.s.store(f"{label} fact {i}", project=label)
        self.s.store("one stray row", project="Lens")   # tiny, accidental label

    def tearDown(self):
        self.s.close()

    def test_project_named_at_gist_head_beats_the_directory(self):
        self.assertEqual(
            project_for_write(self.s, "Widgets 2026-01-05: gears fixed", "/x/toolhome"),
            ("Widgets", "gist"))

    def test_leading_date_then_spaced_name(self):
        self.assertEqual(
            project_named_in_gist(self.s, "2026-01-05: Garden Planner 1.2 shipped"),
            "GardenPlanner")

    def test_mid_sentence_mention_does_not_refile(self):
        self.assertEqual(
            project_for_write(self.s, "fixed the cache that Widgets also uses",
                              "/x/toolhome"),
            ("toolhome", "cwd"))

    def test_tiny_accidental_label_never_captures_a_gist(self):
        self.assertIsNone(project_named_in_gist(self.s, "Lens flare tuning notes"))

    def test_host_memory_directory_is_not_a_project(self):
        self.s.store("x", project="memory")
        home_mem = str(Path.home() / ".claude" / "projects" / "k" / "memory")
        self.assertEqual(project_for_write(self.s, "note with no name", home_mem),
                         (None, ""))

    def test_nothing_named_and_unknown_directory_is_unfiled(self):
        self.assertEqual(project_for_write(self.s, "plain note", "/x/elsewhere"),
                         (None, ""))


class TestBriefActiveProject(unittest.TestCase):
    def setUp(self):
        self.s = mem_store()

    def tearDown(self):
        self.s.close()

    def test_active_project_leads_and_gets_more_rows(self):
        for i in range(10):
            self.s.store(f"feed row {i}", kind="episodic", project="busyfeed",
                         event_time=ago(i * 0.1))
        mine = [self.s.store(f"my session {i}", kind="episodic", project="mine",
                             event_time=ago(20 + i)) for i in range(4)]
        b = multi_brief([("", self.s)], active_project="mine")
        ids = [r["id"] for r in b["recent"]]
        self.assertEqual(ids[:4], mine)
        self.assertEqual(sum(1 for r in b["recent"]
                             if r["project"] == "busyfeed"), 2)

    def test_without_an_active_project_order_is_by_time(self):
        a = self.s.store("older", kind="episodic", project="p1", event_time=ago(5))
        b = self.s.store("newer", kind="episodic", project="p2", event_time=ago(1))
        ids = [r["id"] for r in multi_brief([("", self.s)])["recent"]]
        self.assertEqual(ids, [b, a])


def _transcript(path: Path, cwd: str, *pulls_and_cites):
    lines = [{"type": "user", "timestamp": "2026-10-10T10:00:00Z", "cwd": cwd,
              "message": {"content": "hello"}}]
    for kind, text in pulls_and_cites:
        if kind == "pull":
            lines.append({"type": "user", "message": {"content": [
                {"type": "tool_result", "content": text}]}})
        else:
            lines.append({"type": "assistant", "message": {"content": text}})
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")


class TestPullOnlyScan(unittest.TestCase):
    def test_pulls_are_reported_when_nothing_was_pushed(self):
        with tempfile.TemporaryDirectory() as d:
            _transcript(
                Path(d) / "s.jsonl", "/w/proj",
                ("pull", "--- recent sessions (since 2026-10-03) ---\n"
                         "#11      2026-10-09  epi  a brief row\n"
                         "#12      2026-10-09  epi  another brief row\n"),
                ("pull", "#21      2026-10-01  sem  a searched row\n"),
                ("cite", "per #21 and #11, done"))
            s = us.scan(d)
            self.assertEqual(s["impressions"], 0)
            self.assertEqual(s["memories_pushed"], 0)
            self.assertEqual((s["pull_impressions"], s["pull_referenced"]), (3, 2))
            self.assertEqual((s["brief_impressions"], s["brief_referenced"]), (2, 1))
            report = us.format_report(s)
            self.assertNotIn("no injected blocks", report)
            self.assertIn("pull  deliveries: 3", report)
            self.assertIn("of which brief:  2 delivered, 1 referenced", report)
            self.assertIn("of which search: 1 delivered, 1 referenced", report)


def _home(root: Path, key: str, cwd: str, files: dict) -> Path:
    home = root / key
    (home / "memory").mkdir(parents=True)
    _transcript(home / "sess.jsonl", cwd)
    for name, desc in files.items():
        (home / "memory" / f"{name}.md").write_text(
            f"---\nname: {name}\ndescription: {desc}\n---\n\n{desc}\n")
    return home / "memory"


class TestNativeIngestEveryHome(unittest.TestCase):
    def setUp(self):
        self.s = mem_store()

    def tearDown(self):
        self.s.close()

    def test_projects_root_follows_every_home_under_its_own_project(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _home(root, "-w-Alpha-Alpha", "/w/Alpha/Alpha", {"a1": "alpha fact"})
            _home(root, "-w-Beta_Two", "/w/Beta_Two", {"b1": "beta fact"})
            (root / "-tmp-empty" / "memory").mkdir(parents=True)  # no files
            r = ingest(self.s, d)
            self.assertTrue(r["ok"])
            self.assertEqual((r["imported"], r["homes"]), (2, 2))
            got = {m["gist"]: m["project"] for m in self.s.timeline("0000", "9999")}
            self.assertEqual(got, {"alpha fact": "Alpha", "beta fact": "Beta_Two"})

    def test_rows_left_unfiled_by_an_earlier_ingest_get_their_project(self):
        with tempfile.TemporaryDirectory() as d:
            mdir = _home(Path(d), "-w-Gamma", "/w/Gamma", {"g1": "gamma fact"})
            (mdir.parent / "sess.jsonl").unlink()     # no transcript: unfiled
            ingest(self.s, str(mdir))
            self.assertIsNone(self.s.show("g1", reinforce=False)["project"])
            _transcript(mdir.parent / "sess.jsonl", "/w/Gamma")
            r = ingest(self.s, str(mdir))
            self.assertEqual((r["imported"], r["filed"]), (0, 1))
            self.assertEqual(self.s.show("g1", reinforce=False)["project"], "Gamma")

    def test_a_home_without_transcripts_falls_back_to_a_known_label(self):
        self.s.store("an existing fact", project="Epsilon")
        with tempfile.TemporaryDirectory() as d:
            known = _home(Path(d), "-w-Epsilon", "/w/Epsilon", {"e1": "eps fact"})
            unknown = _home(Path(d), "-w-Zeta", "/w/Zeta", {"z1": "zeta fact"})
            (known.parent / "sess.jsonl").unlink()
            (unknown.parent / "sess.jsonl").unlink()
            ingest(self.s, d)
            self.assertEqual(self.s.show("e1", reinforce=False)["project"], "Epsilon")
            self.assertIsNone(self.s.show("z1", reinforce=False)["project"])

    def test_a_filed_row_is_never_relabelled(self):
        with tempfile.TemporaryDirectory() as d:
            mdir = _home(Path(d), "-w-Delta", "/w/Delta", {"d1": "delta fact"})
            ingest(self.s, str(mdir))
            self.s.conn.execute("UPDATE memory SET project = 'Owner' "
                                "WHERE name = 'd1'")
            ingest(self.s, str(mdir))
            self.assertEqual(self.s.show("d1", reinforce=False)["project"], "Owner")


if __name__ == "__main__":
    unittest.main()
