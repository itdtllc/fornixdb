"""`fornixdb merge`: one store's memory moves into another without losing its
history, and running it again changes nothing."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import hashlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb.core import FrozenStoreError, MemoryStore
from fornixdb.multistore import get_config, set_config
from fornixdb.merge import merge_stores, store_uuid
from fornixdb.prospective import remind


def _rows(s, sql, *a):
    return s.conn.execute(sql, a).fetchall()


class MergeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.src_path, self.tgt_path = d / "laptop.db", d / "hub.db"
        self.src = MemoryStore(db_path=self.src_path)
        self.tgt = MemoryStore(db_path=self.tgt_path)

    def tearDown(self):
        self.src.close()
        self.tgt.close()
        self.tmp.cleanup()

    def merge(self, **kw):
        return merge_stores(self.src_path, self.tgt.conn, **kw)

    def tgt_id_for(self, gist):
        r = _rows(self.tgt, "SELECT id FROM memory WHERE gist = ?", gist)
        self.assertEqual(len(r), 1, gist)
        return r[0][0]


class TestMergeCopiesHistory(MergeBase):
    def setUp(self):
        super().setUp()
        # Give the target rows of its own so source ids collide with them.
        for i in range(3):
            self.tgt.store(f"hub fact {i}", project="Hub")
        self.old = self.src.store("garden status: seeds ordered", kind="semantic",
                                  project="Garden", topics=["status"],
                                  event_time="2026-03-01T09:00:00")
        self.new = self.src.store("garden status: seeds planted", kind="semantic",
                                  project="Garden", topics=["status"],
                                  event_time="2026-04-01T09:00:00")
        self.src.supersede(self.old, self.new)
        self.other = self.src.store("trellis design notes", project="Garden")
        self.src.link(self.new, self.other, "relates")
        self.src.mark_irrelevant(self.other, "watering schedule")

    def test_rows_arrive_with_new_ids_and_original_times(self):
        rep = self.merge(label="laptop")
        self.assertEqual((rep.inserted, rep.already, rep.duplicates), (3, 0, 0))
        new = self.tgt_id_for("garden status: seeds planted")
        r = _rows(self.tgt, "SELECT event_time, project FROM memory WHERE id = ?", new)[0]
        self.assertEqual((r[0], r[1]), ("2026-04-01T09:00:00", "Garden"))
        self.assertEqual(_rows(self.tgt, "SELECT COUNT(*) FROM memory")[0][0], 6)

    def test_supersede_chain_is_remapped_so_lineage_reads_true(self):
        self.merge()
        old = self.tgt_id_for("garden status: seeds ordered")
        new = self.tgt_id_for("garden status: seeds planted")
        r = _rows(self.tgt, "SELECT superseded_by FROM memory WHERE id = ?", old)[0]
        self.assertEqual(r[0], new)
        rel = _rows(self.tgt, "SELECT relation FROM memory_link "
                              "WHERE memory_id = ? AND related_id = ?", new, old)
        self.assertEqual([x[0] for x in rel], ["supersedes"])

    def test_topics_links_and_feedback_follow_the_rows(self):
        rep = self.merge()
        new = self.tgt_id_for("garden status: seeds planted")
        other = self.tgt_id_for("trellis design notes")
        topics = {x[0] for x in _rows(self.tgt, "SELECT tp.name FROM memory_topic mt "
                  "JOIN topic tp ON tp.id = mt.topic_id WHERE mt.memory_id = ?", new)}
        self.assertIn("status", topics)
        self.assertTrue(_rows(self.tgt, "SELECT 1 FROM memory_link WHERE memory_id = ? "
                              "AND related_id = ? AND relation = 'relates'", new, other))
        fb = _rows(self.tgt, "SELECT query FROM recall_feedback WHERE memory_id = ?", other)
        self.assertEqual([x[0] for x in fb], ["watering schedule"])
        self.assertGreaterEqual(rep.links, 2)

    def test_writer_is_stamped_with_the_label_unless_already_set(self):
        self.src.store("written by an assistant", writer="assistant-x")
        self.merge(label="laptop")
        w = dict(_rows(self.tgt, "SELECT gist, writer FROM memory"))
        self.assertEqual(w["trellis design notes"], "laptop")
        self.assertEqual(w["written by an assistant"], "assistant-x")

    def test_timeline_finds_merged_rows_on_their_original_dates(self):
        self.merge()
        rows = self.tgt.timeline("2026-04-01", "2026-04-02")
        self.assertIn("garden status: seeds planted", [r["gist"] for r in rows])


class TestMergeIsSafeToRepeat(MergeBase):
    def setUp(self):
        super().setUp()
        a = self.src.store("first note", topics=["t1"])
        b = self.src.store("second note")
        self.src.link(a, b)

    def snapshot(self):
        h = hashlib.sha256()
        for t in ("memory", "memory_topic", "memory_link", "topic", "recall_feedback"):
            for r in _rows(self.tgt, f"SELECT * FROM {t} ORDER BY 1, 2"):
                h.update(repr(tuple(r)).encode())
        return h.hexdigest()

    def test_second_run_changes_nothing(self):
        self.merge()
        before = self.snapshot()
        rep = self.merge()
        self.assertEqual((rep.inserted, rep.already), (0, 2))
        self.assertEqual(self.snapshot(), before)

    def test_rows_added_to_the_source_later_arrive_on_the_next_run(self):
        self.merge()
        self.src.store("third note, written after the first merge")
        rep = self.merge()
        self.assertEqual((rep.inserted, rep.already), (1, 2))

    def test_dry_run_reports_exact_counts_and_writes_nothing(self):
        before = self.snapshot()
        rep = self.merge(dry_run=True)
        self.assertEqual(rep.inserted, 2)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.merge().inserted, 2)   # the real run matches

    def test_content_already_in_the_target_is_mapped_not_copied(self):
        ev = _rows(self.src, "SELECT event_time FROM memory WHERE gist = 'first note'")[0][0]
        existing = self.tgt.store("first note", event_time=ev)
        rep = self.merge()
        self.assertEqual((rep.inserted, rep.duplicates), (1, 1))
        topics = {x[0] for x in _rows(self.tgt, "SELECT tp.name FROM memory_topic mt "
                  "JOIN topic tp ON tp.id = mt.topic_id WHERE mt.memory_id = ?", existing)}
        self.assertIn("t1", topics)          # the source's topic lands on it


class TestMergeEdges(MergeBase):
    def test_a_taken_name_is_kept_under_a_labelled_name(self):
        self.tgt.store("hub's own status", name="status")
        self.src.store("laptop's status", name="status")
        rep = self.merge(label="laptop")
        self.assertEqual(rep.renamed, [("status", "status@laptop")])
        names = dict(_rows(self.tgt, "SELECT gist, name FROM memory"))
        self.assertEqual(names["hub's own status"], "status")
        self.assertEqual(names["laptop's status"], "status@laptop")

    def _update(self, gist, label):
        old = _rows(self.src, "SELECT id FROM memory WHERE name = 'task'")
        new = self.src.store(gist, name=None if old else "task")
        if old:
            self.src.supersede(old[0][0], new)
            self.src.conn.execute("UPDATE memory SET name = NULL WHERE id = ?", old[0])
            self.src.conn.execute("UPDATE memory SET name = 'task' WHERE id = ?", (new,))
            self.src.conn.commit()
        self.merge(label=label, sync=True)

    def _filed_updates(self, label, steps):
        """The hub holds its own note; `label` updates one of the same name and
        syncs after each step. Returns {gist: name} for the rows with a name."""
        self.tgt.store("hub's own note", name="task")
        for i in range(steps):
            self._update(f"step {i}", label)
        return dict(_rows(self.tgt, "SELECT gist, name FROM memory WHERE name IS NOT NULL"))

    def test_a_labelled_name_follows_its_newest_version(self):
        names = self._filed_updates("laptop", 4)
        self.assertEqual(names, {"hub's own note": "task", "step 3": "task@laptop"})

    def test_a_label_ending_in_a_number_is_not_cut(self):
        names = self._filed_updates("pc-2", 3)
        self.assertEqual(names, {"hub's own note": "task", "step 2": "task@pc-2"})

    def test_a_labelled_name_left_behind_is_moved_at_the_next_update(self):
        self._filed_updates("laptop", 3)
        c = self.tgt.conn             # as an earlier version left it
        for gist, name in (("step 2", "task@laptop-3"), ("step 0", "task@laptop"),
                           ("step 1", "task@laptop-2")):
            c.execute("UPDATE memory SET name = ? WHERE gist = ?", (name, gist))
        c.commit()
        self._update("step 3", "laptop")
        names = dict(_rows(self.tgt, "SELECT name, gist FROM memory WHERE name IS NOT NULL"))
        self.assertEqual(names["task@laptop"], "step 3")
        self.assertEqual(names["task"], "hub's own note")

    def test_reminders_keep_their_delivery_state(self):
        remind(self.src, "water the seedlings", "in 3 days")
        rep = self.merge()
        self.assertEqual(rep.reminders, 1)
        self.assertEqual(_rows(self.tgt, "SELECT COUNT(*) FROM prospective "
                                         "WHERE delivered_at IS NULL")[0][0], 1)

    def test_unpromoted_jots_come_along_once(self):
        self.src.jot("half a thought")
        self.assertEqual(self.merge().jots, 1)
        self.assertEqual(self.merge().jots, 0)

    def test_frozen_target_refuses(self):
        self.src.store("x")
        self.tgt.conn.execute("INSERT INTO meta(key, value) VALUES ('frozen', 'on')")
        self.tgt.conn.commit()
        with self.assertRaises(FrozenStoreError):
            self.merge()

    def test_a_store_cannot_merge_into_itself(self):
        with self.assertRaises(ValueError):
            merge_stores(self.tgt_path, self.tgt.conn)

    def test_source_content_is_untouched(self):
        self.src.store("leave me be")
        self.src.close()
        def content():
            c = sqlite3.connect(self.src_path)
            try:
                return [tuple(r) for r in c.execute("SELECT * FROM memory ORDER BY id")]
            finally:
                c.close()
        before = content()
        self.merge()
        self.assertEqual(content(), before)
        c = sqlite3.connect(self.src_path)
        try:   # ...and it now carries an identity for the next merge
            self.assertTrue(store_uuid(c, create=False))
        finally:
            c.close()
        self.src = MemoryStore(db_path=self.src_path)


class TestMergeAliases(MergeBase):
    """Project aliases describe the memories' labels, so they travel with them."""

    def aliases(self):
        from fornixdb.context import ordered_alias_groups
        return ordered_alias_groups(self.tgt)

    def test_source_groups_arrive_in_an_empty_target(self):
        set_config(self.src, "project_aliases", "Widgets=widget-app,OldWidgets")
        self.src.store("a fact", "d")
        rep = self.merge()
        self.assertEqual(self.aliases(), [["Widgets", "widget-app", "OldWidgets"]])
        self.assertEqual(rep.aliases, 3)

    def test_union_keeps_the_targets_canonical_first(self):
        set_config(self.tgt, "project_aliases", "GardenPlanner=garden")
        set_config(self.src, "project_aliases", "garden=gp-old; Lens=lens-tool")
        self.merge()
        self.assertEqual(self.aliases(), [["GardenPlanner", "garden", "gp-old"],
                                          ["Lens", "lens-tool"]])

    def test_group_spanning_two_target_groups_joins_them(self):
        set_config(self.tgt, "project_aliases", "A=a1; B=b1")
        set_config(self.src, "project_aliases", "a1=b1")
        self.merge()
        self.assertEqual(self.aliases(), [["A", "a1", "B", "b1"]])

    def test_nothing_new_writes_nothing_and_dry_run_rolls_back(self):
        set_config(self.tgt, "project_aliases", "Widgets=widget-app")
        set_config(self.src, "project_aliases", "widget-app=Widgets")
        self.assertEqual(self.merge().aliases, 0)
        set_config(self.src, "project_aliases", "Widgets=widget-app; Lens=lens-tool")
        self.assertEqual(self.merge(dry_run=True).aliases, 2)
        self.assertEqual(self.aliases(), [["Widgets", "widget-app"]])

    def test_other_settings_stay_behind(self):
        set_config(self.src, "transcripts_path", "/somewhere/only/on/the/laptop")
        self.merge()
        self.assertIsNone(get_config(self.tgt, "transcripts_path"))


if __name__ == "__main__":
    unittest.main()
