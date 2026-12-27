"""Memories survive merging, syncing, tiering, budgets, moving and backup."""
import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import os
import random
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import budget, sync
from fornixdb.backup import backup
from fornixdb.consolidate import gist_backfill
from fornixdb.core import MemoryStore
from fornixdb.merge import merge_stores, store_uuid
from fornixdb.multistore import set_config
from fornixdb.tiers import tier_down

T = "2026-12-01T10:00:00"
LATER = "2026-12-02T10:00:00"      # a second is all that tells quick writes apart


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.a, self.b = self.open("a"), self.open("b")

    def open(self, name):
        s = MemoryStore(self.dir / f"{name}.db")
        self.addCleanup(s.close)
        return s

    def merge(self, **kw):
        return merge_stores(self.dir / "a.db", self.b.conn, label="a", **kw)

    def live(self, s, q):
        return [r["gist"] for r in s.recall(q, embedder=False)]

    def old(self, s, gist, detail, days, salience=0.05):
        when = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
        i = s.store(gist, detail, kind="episodic", salience=salience, event_time=when)
        s.conn.execute("UPDATE memory SET recorded_time = ? WHERE id = ?", (when, i))
        s.conn.commit()
        return i

    def tiered(self, s):
        cold = self.old(s, "boiler visit", "the boiler part number is BX-77", 400)
        cons = self.old(s, "roof session", "roofer phone 555-0100", 100, 0.12)
        self.assertEqual({k: v for k, v in tier_down(s).items() if k != "pressure"},
                         {"cold": 1, "consolidated": 1})
        return cold, cons


class TestMergeKeepsLiveRows(Base):
    def test_same_text_twice_under_one_name(self):
        for _ in range(2):
            self.a.store("item 123: accepted", name="item-123", event_time=T)
        for sync_ in (False, True):
            self.merge(sync=sync_)
            self.assertEqual(self.live(self.b, "item 123"), ["item 123: accepted"])
            row = self.b.show("item-123", reinforce=False)
            self.assertIsNone(row["superseded_by"])
        self.assertEqual(self.b.conn.execute("SELECT COUNT(*) FROM memory "
                         "WHERE superseded_by = id").fetchone()[0], 0)

    def test_forgotten_then_stored_again(self):
        self.a.tombstone(self.a.store("door code is 4411", event_time=T))
        self.a.store("door code is 4411", event_time=T)
        self.merge()
        self.assertEqual(self.live(self.b, "door code"), ["door code is 4411"])

    def test_a_forgotten_copy_in_the_target(self):
        self.b.tombstone(self.b.store("alarm code is 7788", event_time=T))
        self.a.store("alarm code is 7788", event_time=T)
        self.assertEqual(self.merge().inserted, 1)
        self.assertEqual(self.live(self.b, "alarm code"), ["alarm code is 7788"])

    def test_two_retired_editions_with_one_text(self):
        for g in ("same", "same", "newer"):
            self.a.store(g, name="n", event_time=T)
        self.merge()
        self.assertEqual([r["gist"] for r in self.b.lineage("n")], ["newer", "same"])

    def test_dry_run_writes_no_identity(self):
        self.a.store("x")
        self.assertEqual(self.merge(dry_run=True).inserted, 1)
        for s in (self.a, self.b):
            self.assertIsNone(store_uuid(s.conn, create=False))


class TestSyncRoundTrip(Base):
    """a is a computer, b the server's store; pages go by file, no network."""

    def setUp(self):
        super().setUp()
        for s in (self.a, self.b):
            sync.enable_journal(s.conn)
        self.n = 0

    def _page(self):
        self.n += 1
        return self.dir / f"page{self.n}.db"

    def push(self):
        rows = self.a.conn.execute("SELECT memory_id, what FROM sync_journal").fetchall()
        p = self._page()
        sync.build_delta(self.a.conn, {r[0] for r in rows}, p, untag=sync._untagged(rows),
                         unlink=sync._unlinked(rows),
                         origins={m: (store_uuid(self.b.conn), s) for s, m in
                                  self.a.conn.execute(
                                      "SELECT source_row, memory_id FROM merge_origin")})
        self.a.conn.execute("DELETE FROM sync_journal")
        self.a.conn.commit()
        return merge_stores(p, self.b.conn, label="a", sync=True)

    def corrections(self):
        p = self._page()
        sync.corrections_page(self.b.conn, 0, store_uuid(self.a.conn), [], p)
        return sync.apply_corrections(self.a.conn, p, store_uuid(self.b.conn), label="srv")

    def pull(self, loose=True, client=True):
        p = self._page()
        sync.server_page(self.b.conn, 0, p,
                         client=store_uuid(self.a.conn) if client else None)
        return merge_stores(p, self.a.conn, label="srv", sync=True, keep_journal=False,
                            loose=loose)

    def test_a_repeated_text_stays_live_on_both_sides(self):
        for _ in range(2):
            self.a.store("item 123: accepted", name="item-123", event_time=T)
        self.push()
        self.corrections()
        for s in (self.a, self.b):
            self.assertEqual(self.live(s, "item 123"), ["item 123: accepted"])

    def test_two_way_supersede_comes_back(self):
        for client in (True, False):            # a new server names the rows, an old one not
            i = self.a.store(f"plan {client}", event_time=T)
            self.push()
            sid = self.b.conn.execute("SELECT id FROM memory WHERE gist = ? "
                                      "ORDER BY id DESC", (f"plan {client}",)).fetchone()[0]
            self.b.supersede(sid, self.b.store(f"better plan {client}"))
            self.pull(client=client)
            self.assertIsNotNone(self.a.show(i)["superseded_time"], client)

    def _back_to_backup(self, s, name):
        """A copy of `s` as it is now, to go on from later."""
        copy = self.dir / f"{name}-copy.db"
        c = sqlite3.connect(copy)
        s.conn.backup(c)
        c.close()
        return copy

    def test_a_computer_restored_from_a_backup_gets_its_rows_back(self):
        self.a.store("note one")
        self.push()
        self.pull()
        copy = self._back_to_backup(self.a, "a")
        self.a.store("tax deadline is April 15")
        self.push()
        self.pull()
        self.a = MemoryStore(copy)              # its numbers are given out again
        self.addCleanup(self.a.close)
        new = self.a.store("dentist on Friday", recorded_time=LATER)
        self.push()
        self.pull()
        self.assertEqual(self.live(self.a, "tax deadline"), ["tax deadline is April 15"])
        self.assertEqual(self.live(self.b, "dentist"), ["dentist on Friday"])
        tax = self.b.recall("tax deadline", embedder=False)[0]["id"]
        self.b.supersede(tax, self.b.store("tax deadline is April 18"))
        self.pull()
        self.assertIsNone(self.a.show(new)["superseded_time"])
        self.assertEqual(self.live(self.a, "tax deadline"), ["tax deadline is April 18"])

    def test_push_only_corrections_after_a_backup(self):
        self.a.store("note one")
        self.push()
        copy = self._back_to_backup(self.a, "a")
        self.a.store("tax deadline is April 15")
        self.push()
        self.a = MemoryStore(copy)
        self.addCleanup(self.a.close)
        new = self.a.store("dentist on Friday", recorded_time=LATER)     # not sent yet
        self.b.tombstone(self.b.recall("tax deadline", embedder=False)[0]["id"])
        self.corrections()
        self.assertIsNone(self.a.show(new)["superseded_time"])

    def test_a_server_restored_from_a_backup(self):
        i = self.a.store("note one")
        self.push()
        self.pull()
        copy = self._back_to_backup(self.b, "b")
        j = self.a.store("tax deadline is April 15")
        self.push()
        self.pull()
        self.b = MemoryStore(copy)
        self.addCleanup(self.b.close)
        other = self.b.store("written on the server", recorded_time=LATER)
        self.a.supersede(j, self.a.store("tax deadline is April 18"))
        self.push()
        self.assertIsNone(self.b.show(other)["superseded_time"])
        self.assertEqual(self.live(self.b, "tax deadline"), ["tax deadline is April 18"])
        self.pull()
        self.assertEqual(self.live(self.a, "written server"), ["written on the server"])
        self.assertIsNone(self.a.show(i)["superseded_time"])

    def test_an_edit_in_place_is_still_the_same_memory(self):
        i = self.a.store("a long gist")
        self.push()
        self.a.conn.execute("UPDATE memory SET gist = 'a gist' WHERE id = ?", (i,))
        self.a.conn.commit()
        sid = self.b.recall("long gist", embedder=False)[0]["id"]
        self.b.supersede(sid, self.b.store("a better one"))
        self.pull()
        self.assertIsNotNone(self.a.show(i)["superseded_time"])

    def test_a_note_both_sides_had_and_one_reworded(self):
        for undo_first in (False, True):
            g = f"meeting notes {undo_first}: the roof quote is 8,400, starting in March"
            sid = self.b.store(g, event_time=T, recorded_time=T)
            i = self.a.store(g, event_time=T, recorded_time=LATER)
            self.push()
            if undo_first:                      # the computer has no pair of its own yet
                self.pull()
            self.a.set_gist(i, f"roof quote 8,400 {undo_first}")
            self.a.supersede(i, self.a.store(f"roof quote is now 9,100 {undo_first}"))
            self.push()
            self.assertIsNotNone(self.b.show(sid)["superseded_time"], undo_first)

    def test_a_pair_made_before_the_times_were_kept(self):
        g = "meeting notes: the roof quote is 8,400"
        sid = self.b.store(g, event_time=T, recorded_time=T)
        i = self.a.store(g, event_time=T, recorded_time=LATER)
        self.push()
        self.b.conn.execute("DELETE FROM merge_same")
        self.b.conn.commit()
        self.a.tag(i, "house")
        self.push()
        self.a.set_gist(i, "roof quote 8,400")
        self.a.supersede(i, self.a.store("roof quote is now 9,100"))
        self.push()
        self.assertIsNotNone(self.b.show(sid)["superseded_time"])

    def test_a_reworded_one_retired_on_the_server(self):
        for page in (self.corrections, self.pull):
            g = f"the gate code is 4411, {page.__name__}"
            sid = self.b.store(g, event_time=T, recorded_time=T)
            i = self.a.store(g, event_time=T, recorded_time=LATER)
            self.push()
            self.a.set_gist(i, f"gate 4411 {page.__name__}")
            self.b.tombstone(sid)
            page()
            self.assertIsNotNone(self.a.show(i)["superseded_time"], page.__name__)

    def test_detail_travels_and_topics_come_off(self):
        cold, cons = self.tiered(self.a)
        self.a.tag(cold, "house")
        self.a.tag(cold, "wrong")
        fb = self.a.mark_irrelevant(cons, "boiler", embedder=False)
        self.push()
        self.a.untag(cold, "wrong")
        self.a.untag(cold, "house")
        self.a.tag(cold, "house")               # put back: stays
        self.a.retract_feedback(fb)
        self.push()
        got = {r["gist"]: self.b.show(r["id"], reinforce=False) for r in
               self.b.conn.execute("SELECT id, gist FROM memory").fetchall()}
        self.assertEqual(got["boiler visit"]["detail"], "the boiler part number is BX-77")
        self.assertEqual(got["roof session"]["detail"], "roofer phone 555-0100")
        self.assertEqual(got["boiler visit"]["topics"], ["house"])
        self.assertIsNotNone(self.b.list_feedback()[0]["retracted"])

    def links(self, store):
        return {tuple(r) for r in store.conn.execute(
            "SELECT a.gist, b.gist, l.relation FROM memory_link l JOIN memory a ON "
            "a.id = l.memory_id JOIN memory b ON b.id = l.related_id")}

    def test_a_removed_link_goes_both_ways(self):
        self.b.store("only here, so the numbers differ")
        x, y, z = (self.a.store(g) for g in ("the shed plan", "the roof quote", "a recipe"))
        self.a.link(x, y, "refines")
        self.a.link(x, z)
        self.a.link(z, y)
        self.push()
        self.assertEqual(len(self.links(self.b)), 3)
        self.a.unlink(x, z)
        self.a.unlink(z, y)
        self.a.link(z, y)                          # put back: stays
        self.push()
        kept = {("the shed plan", "the roof quote", "refines"),
                ("a recipe", "the roof quote", "relates")}
        self.assertEqual(self.links(self.b), kept)
        ids = {r["gist"]: r["id"] for r in self.b.conn.execute("SELECT id, gist FROM memory")}
        self.b.unlink(ids["a recipe"], ids["the roof quote"])
        self.pull()
        self.assertEqual(self.links(self.a), {("the shed plan", "the roof quote", "refines")})

    def test_a_pruned_memorys_links_are_not_news(self):
        x, y = self.a.store("the shed plan"), self.a.store("the roof quote")
        self.a.link(x, y)
        self.a.conn.execute("DELETE FROM memory WHERE id = ?", (y,))
        self.a.conn.commit()
        self.assertEqual(sync._unlinked(self.a.conn.execute(
            "SELECT memory_id, what FROM sync_journal")), set())

    def test_an_older_journal_learns_the_new_changes(self):
        self.a.conn.execute("DROP TRIGGER sync_j_untag")
        self.a.conn.execute("DROP TRIGGER sync_j_unlink")
        self.assertTrue(sync._outdated(self.a.conn))
        sync.enable_journal(self.a.conn)
        self.assertFalse(sync._outdated(self.a.conn))


class TestTieredDetail(Base):
    def test_merge_carries_it(self):
        self.tiered(self.a)
        self.merge()
        self.assertEqual({self.b.show(i)["detail"] for i in (1, 2)},
                         {"the boiler part number is BX-77", "roofer phone 555-0100"})
        self.assertEqual(self.merge().already, 2)

    def test_a_handed_over_file_cannot_name_a_file_here(self):
        cold, _ = self.tiered(self.a)
        self.a.close()
        moved = self.dir / "x" / "a.db"
        moved.parent.mkdir()
        shutil.copy(self.dir / "a.db", moved)       # without its archive folder
        rep = merge_stores(moved, self.b.conn)
        self.assertEqual(rep.no_detail, 1)

    def test_moved_store_and_missing_file(self):
        cold, _ = self.tiered(self.a)
        self.a.close()
        there = self.dir / "new home"
        there.mkdir()
        shutil.move(self.dir / "a.db", there / "moved.db")
        shutil.move(self.dir / "a.archive", there / "moved.archive")
        s = MemoryStore(there / "moved.db")
        self.addCleanup(s.close)
        self.assertEqual(s.show(cold)["detail"], "the boiler part number is BX-77")
        shutil.rmtree(there / "moved.archive")
        got = s.show(cold)
        self.assertIsNone(got["detail"])
        self.assertIn("archive", got["detail_note"])

    def test_a_backup_is_whole(self):
        cold, cons = self.tiered(self.a)
        out = backup([self.dir / "a.db"], self.dir / "bk")
        self.assertEqual(out["missing"], {})
        shutil.rmtree(self.dir / "a.archive")
        s = MemoryStore(out["written"][0])
        self.addCleanup(s.close)
        self.assertEqual(s.show(cold)["detail"], "the boiler part number is BX-77")
        self.assertEqual(s.show(cons)["detail"], "roofer phone 555-0100")

    def test_a_row_an_older_backfill_split_is_put_together(self):
        _, cons = self.tiered(self.a)
        self.a.conn.execute("UPDATE memory SET detail = 'overflow of the gist' "
                            "WHERE id = ?", (cons,))
        self.a.conn.commit()
        tier_down(self.a, force_pressure=True)
        self.assertEqual(self.a.show(cons)["detail"],
                         "overflow of the gist\n\nroofer phone 555-0100")

    def test_gist_backfill_keeps_the_archived_detail(self):
        for i in self.tiered(self.a):
            before = self.a.show(i, reinforce=False)["detail"]
            self.a.conn.execute("UPDATE memory SET gist = ? WHERE id = ?",
                                ("word " * 110, i))
            self.a.conn.commit()
            gist_backfill(self.a, apply=True)
            self.assertIn(before, self.a.show(i, reinforce=False)["detail"])
            tier_down(self.a, force_pressure=True)
            self.assertIn(before, self.a.show(i, reinforce=False)["detail"])


class TestBudgetDeletesOnlyWhatHelps(Base):
    def fill(self, s, n, kind="episodic", size=4000):
        for i in range(n):
            s.store(f"{kind} note {i}", os.urandom(size // 2).hex(), kind=kind)
        budget._vacuum(s)

    def test_a_reader_does_not_cost_the_store_its_memories(self):
        self.fill(self.a, 200)
        self.a.conn.execute("PRAGMA busy_timeout = 100")
        size = budget.store_bytes(self.a)
        set_config(self.a, "disk_budget_mb", f"{size * 0.97 / 1e6:.3f}")
        set_config(self.a, "budget_policy", "prune")
        r = sqlite3.connect(self.dir / "a.db")
        self.addCleanup(r.close)
        r.execute("BEGIN")
        r.execute("SELECT COUNT(*) FROM memory").fetchone()
        self.a.store("newcomer")
        self.assertGreater(self.a.stats()["memories"], 130)

    def test_only_as_many_go_as_must(self):
        rnd = random.Random(1)
        words = ["".join(rnd.choices("abcdefghijklmnopqrstuvwxyz", k=rnd.randint(3, 9)))
                 for _ in range(2000)]
        for i in range(400):
            self.a.store(f"note {i}", " ".join(rnd.choices(words, k=450)), kind="feedback")
        self.a.conn.commit()
        budget._vacuum(self.a)
        size = budget.store_bytes(self.a) / 1e6
        r = budget.shrink(self.a, size * 0.9)
        self.assertTrue(r["reached"])
        self.assertLess(r["pruned"]["deleted"], 400 * 0.2)

    def test_a_small_store_does_not_pay_for_a_big_one(self):
        self.fill(self.a, 30)
        self.fill(self.a, 10, "feedback")
        self.fill(self.b, 300)
        stores = [{"path": str((self.dir / f"{n}.db").resolve()), "label": n, "memories": 0,
                   "mb": budget._path_footprint(self.dir / f"{n}.db")} for n in "ab"]
        with mock.patch.object(budget, "machine_budget", return_value=(6e5, "prune", False)), \
                mock.patch.object(budget, "machine_usage", return_value={
                    "stores": stores, "total_mb": sum(s["mb"] for s in stores)}):
            with self.assertRaises(budget.DiskBudgetExceededError):
                self.a.store("one small note")
        self.assertEqual(self.a.stats()["memories"], 40)

    def test_a_budget_below_an_empty_store_deletes_nothing(self):
        self.fill(self.a, 20)
        set_config(self.a, "disk_budget_mb", "0.01")
        set_config(self.a, "budget_policy", "prune")
        with self.assertRaises(budget.DiskBudgetExceededError):
            self.a.store("x")
        self.assertEqual(self.a.stats()["memories"], 20)


class TestNewerStore(Base):
    def test_a_newer_versions_number_is_left(self):
        self.a.conn.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
        self.a.conn.commit()
        s = self.open("a")
        self.assertEqual(s.conn.execute("SELECT value FROM meta WHERE key = "
                                        "'schema_version'").fetchone()[0], "999")


if __name__ == "__main__":
    unittest.main()
