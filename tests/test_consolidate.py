import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

os.environ["FORNIXDB_VECTORS"] = "off"  # deterministic: no ambient-model auto-embed
os.environ["FORNIXDB_TRANSCRIPTS"] = "off"  # dream must not scan this machine's
                                            # real ~/.claude/projects from tests

from fornixdb import consolidate
from fornixdb.consolidate import (CHRONIC_MIN_PUSHES, DIAL_MIN_IMPRESSIONS,
                                  DIAL_MIN_SHADOW, RESOLUTION_COSINE,
                                  RESOLUTION_STRONG_COSINE, _dream_narrative,
                                  _gist_problem, _subject_words, dial_report,
                                  dream, propose, status, supersede_suggestion)
from fornixdb.core import FrozenStoreError, MemoryStore
from fornixdb.multistore import set_config
from fornixdb.vectors import cosine, embed_memory, from_blob, similar

from test_vectors import FakeEmbedder


def file_store(tmp):
    return MemoryStore(db_path=Path(tmp) / "t.db")


def _age(store, mem_id, days):
    old = (datetime.now() - timedelta(days=days)).isoformat()
    store.conn.execute(
        "UPDATE memory SET recorded_time=?, last_recalled=NULL, event_time=? WHERE id=?",
        (old, old, mem_id))
    store.conn.commit()


class TestPropose(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = file_store(self.tmp.name)
        self.emb = FakeEmbedder()

    def tearDown(self):
        self.s.close()  # Windows can't delete an open db file
        self.tmp.cleanup()

    def _session(self, gist="Session 2026-06-01 (9 user turns): fix the bug",
                 **kw):
        return self.s.store(gist, "transcript summary", kind="episodic",
                            source="claude-code-transcript",
                            source_ref="/tmp/x.jsonl", **kw)

    # ---------------------------------------------------------- distillation

    def test_undistilled_session_proposed_with_transcript_path(self):
        mid = self._session()
        work = propose(self.s)
        self.assertEqual([d["id"] for d in work["distill"]], [mid])
        self.assertEqual(work["distill"][0]["transcript"], "/tmp/x.jsonl")

    def test_distilled_tag_excludes_session(self):
        mid = self._session()
        self.s.tag(mid, "distilled")
        self.assertEqual(propose(self.s)["distill"], [])

    def test_fully_decayed_session_not_proposed(self):
        mid = self._session(salience=0.3)
        _age(self.s, mid, 400)  # decayed to the episodic floor
        self.assertEqual(propose(self.s)["distill"], [])

    def test_tombstoned_session_not_proposed(self):
        mid = self._session()
        self.s.tombstone(mid)
        self.assertEqual(propose(self.s)["distill"], [])

    def test_non_transcript_episodic_not_proposed(self):
        self.s.store("milestone shipped", kind="episodic", source="checkpoint")
        self.assertEqual(propose(self.s)["distill"], [])

    def test_distill_ordered_by_effective_salience(self):
        older = self._session(gist="Session A", salience=0.5)
        _age(self.s, older, 44)
        newer = self._session(gist="Session B", salience=0.5)
        work = propose(self.s)
        self.assertEqual([d["id"] for d in work["distill"]], [newer, older])

    # ------------------------------------------------------------ poor gists

    def test_gist_heuristics(self):
        self.assertIsNotNone(_gist_problem("x" * 401, None))
        self.assertIsNotNone(_gist_problem("a1b2 3f9e 77ab c0de", None))
        self.assertIsNotNone(_gist_problem("the fix", "the fix was to retry"))
        self.assertIsNone(_gist_problem("plain healthy gist", "other detail"))
        # #2: gist==detail (a normal one-liner) and detail only a little longer
        # are NOT flagged — only a gist that truncates MUCH longer detail is
        self.assertIsNone(_gist_problem("a one line memory fact",
                                        "a one line memory fact"))
        self.assertIsNone(_gist_problem("the cache size is 512mb",
                                        "the cache size is 512mb by default"))

    def test_readable_numbers_are_not_noise(self):
        for g in ("2026-07-20: prefill 3.3x (1936 tok/s), 42.6 tok/s, 100% vs 90%",
                  "v1.24.1 -> v1.25.0 on 12/21 at 11:29, 0 waiting",
                  "cache 512MB + 2GB = 2.5GB, 8-10 ms, L5 only"):
            self.assertIsNone(_gist_problem(g, None), g)
        # hashes, coordinates in codes, and bare numbers still are
        for g in ("commit d61c069 5df803f 4cf3e91",
                  "covered: hn|x|52,-176; hn|x|19,-155",
                  "12 34 56"):
            self.assertIsNotNone(_gist_problem(g, None), g)

    def test_poor_gist_proposed_with_reason(self):
        ok = self.s.store("a perfectly healthy gist", "detail")
        bad = self.s.store("x", "detail")
        self.s.set_gist(bad, "x" * 450)      # the write path would split it
        work = propose(self.s)
        ids = [g["id"] for g in work["gists"]]
        self.assertIn(bad, ids)
        self.assertNotIn(ok, ids)
        self.assertIn("chars", work["gists"][0]["problem"])

    def test_pending_distill_sessions_skip_gist_check(self):
        # templated session gists get rewritten by distillation, not gist repair
        self._session(gist="Session 2026: " + "x" * 250)
        self.assertEqual(propose(self.s)["gists"], [])

    # ------------------------------------------------------- merges / contras

    def _pair(self, g1, g2, kind="semantic", kind2=None):
        a = self.s.store(g1, kind=kind)
        b = self.s.store(g2, kind=kind2 or kind)
        embed_memory(self.s, self.emb, a)
        embed_memory(self.s, self.emb, b)
        return a, b

    def test_near_duplicates_proposed_as_merge(self):
        a, b = self._pair("the deploy script reads config from env",
                          "the deploy script reads config from env always")
        work = propose(self.s)
        self.assertEqual(len(work["merges"]), 1)
        self.assertCountEqual(work["merges"][0]["ids"], [a, b])
        self.assertGreaterEqual(work["merges"][0]["cosine"], 0.88)

    def test_the_same_words_about_another_release_are_not_a_merge(self):
        text = "the server on the desk was upgraded to {} and the check passed"
        a, b = self._pair(text.format("1.2.0"), text.format("1.3.0"))
        with mock.patch("fornixdb.consolidate.cosine", return_value=0.95):
            work = propose(self.s)
            self.assertEqual(work["merges"], [])
            self.assertCountEqual(work["contradictions"][0]["ids"], [a, b])
            self.s.set_gist(b, text.format("1.2.0") + " again")
            embed_memory(self.s, self.emb, b)
            self.assertEqual(len(propose(self.s)["merges"]), 1)

    def test_dated_reports_come_after_facts_in_the_contradictions(self):
        self._pair("2026-08-01: the desk was checked", "2026-08-02: the lamp was checked")
        facts = self._pair("the desk has one launcher icon", "the desk has two launcher icons")
        def cos(a, b):
            return 0.8
        with mock.patch("fornixdb.consolidate.cosine", side_effect=cos):
            work = propose(self.s)["contradictions"]
        self.assertEqual(len(work), 6)                     # nothing is dropped
        self.assertCountEqual(work[-1]["gists"], ["2026-08-01: the desk was checked",
                                                  "2026-08-02: the lamp was checked"])
        self.assertIn(set(facts), [set(w["ids"]) for w in work[:-1]])

    def test_different_kinds_never_merge(self):
        self._pair("the deploy script reads config from env",
                   "the deploy script reads config from env always",
                   kind="semantic", kind2="reference")
        work = propose(self.s)
        self.assertEqual(work["merges"], [])
        self.assertEqual(work["contradictions"], [])

    def test_tombstoned_rows_excluded_from_pairs(self):
        a, _ = self._pair("the deploy script reads config from env",
                          "the deploy script reads config from env always")
        self.s.tombstone(a)
        self.assertEqual(propose(self.s)["merges"], [])

    def test_supersede_linked_pair_not_reproposed(self):
        a, b = self._pair("the deploy script reads config from env",
                          "the deploy script reads config from env always")
        self.s.supersede(a, b)
        self.assertEqual(propose(self.s)["merges"], [])

    def test_mid_band_pair_is_contradiction_candidate(self):
        a, b = self._pair("retry the upload three times on failure",
                          "never retry the upload three times")
        work = propose(self.s)
        all_ids = [set(m["ids"]) for m in work["merges"] + work["contradictions"]]
        self.assertIn({a, b}, all_ids)

    def test_unrelated_pair_not_proposed(self):
        self._pair("retry the upload on failure",
                   "the chart renders with a blue axis")
        work = propose(self.s)
        self.assertEqual(work["merges"], [])
        self.assertEqual(work["contradictions"], [])

    def test_episodic_rows_excluded_from_pairs(self):
        # two similar SESSION summaries are distinct timeline events, not a heal
        # candidate or an association — episodic is excluded from the pair scan
        a = self.s.store("Chat day one reviewed the deploy pipeline", kind="episodic")
        b = self.s.store("Chat day two reviewed the deploy pipeline", kind="episodic")
        embed_memory(self.s, self.emb, a)
        embed_memory(self.s, self.emb, b)
        work = propose(self.s)
        flat = {i for p in work["merges"] + work["contradictions"]
                + work["associations"] for i in p["ids"]}
        self.assertNotIn(a, flat)
        self.assertNotIn(b, flat)

    def test_no_embeddings_means_empty_pair_lists(self):
        self.s.store("alpha fact")
        self.s.store("alpha fact again")
        work = propose(self.s)
        self.assertEqual(work["merges"], [])
        self.assertEqual(work["contradictions"], [])

    # -------------------------------------------------------- new primitives

    def test_set_gist_reembeds_in_place_when_model_available(self):
        mid = self.s.store("wrong words here", "stable detail")
        embed_memory(self.s, self.emb, mid)
        self.s.set_gist(mid, "rocketship launch checklist", embedder=self.emb)
        hits = self.s.recall("rocketship", embedder=False)
        self.assertEqual([h["id"] for h in hits], [mid])       # FTS updated
        self.assertEqual(self.s.recall("wrong words", embedder=False), [])
        # the vector now carries the NEW meaning — no window where a bulk
        # consolidation pass leaves the row semantically invisible
        best = dict(similar(self.s, self.emb, "rocketship launch"))
        self.assertGreater(best.get(mid, 0.0), 0.5)

    def test_set_gist_without_model_drops_stale_vector(self):
        # no embedder resolvable (vectors off here): the stale vector must
        # still go — a wrong vector is worse than none — and the row waits
        # for backfill / the gap auto-heal to re-embed it.
        mid = self.s.store("wrong words here", "stable detail")
        embed_memory(self.s, self.emb, mid)
        self.s.set_gist(mid, "rocketship launch checklist")
        left = self.s.conn.execute(
            "SELECT count(*) c FROM embedding WHERE memory_id=?", (mid,)).fetchone()
        self.assertEqual(left["c"], 0)

    def test_supersede_hands_off_name_handle(self):
        old = self.s.store("v1 of the fact", name="the-fact")
        new = self.s.store("v2 of the fact")
        self.s.supersede(old, new)
        self.assertEqual(self.s.show("the-fact", reinforce=False)["id"], new)

    def test_supersede_keeps_successors_own_name(self):
        old = self.s.store("v1", name="old-name")
        new = self.s.store("v2", name="new-name")
        self.s.supersede(old, new)
        self.assertEqual(self.s.show("new-name", reinforce=False)["id"], new)
        self.assertEqual(self.s.show("old-name", reinforce=False)["id"], old)

    def test_status_still_reports_due(self):
        self.assertTrue(status(self.s)["due"])

    # ----------------------------------------------------------- sleep / dream

    def test_an_empty_store_is_not_called_tidy(self):
        rep = dream(self.s)
        self.assertEqual(rep["counts"]["total"], 0)
        self.assertIn("no memories to dream about yet", rep["narrative"])
        self.assertNotIn("tidy", rep["narrative"])
        self.assertIn("status", rep)
        self.assertIn("work", rep)

    def test_a_store_with_nothing_to_do_is_tidy(self):
        m = self.s.store("the kettle is in the left cupboard", kind="semantic")
        self.s.tag(m, "kitchen")
        rep = dream(self.s)
        self.assertEqual(rep["counts"]["total"], 0)
        self.assertIn("memories are tidy", rep["narrative"])

    def test_a_long_list_of_gists_is_cut_and_says_so(self):
        import contextlib
        import io
        from fornixdb.cli import LONG_LIST_SHOWN, main
        for i in range(LONG_LIST_SHOWN + 3):
            self.s.store("5df803f d61c069 4cf3e91 " + str(i), kind="semantic")
        for cmd in (["dream"], ["consolidate", "propose"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                main(["--db", str(Path(self.tmp.name) / "t.db"), *cmd])
            self.assertEqual(out.getvalue().count("tokens are codes, not words"), LONG_LIST_SHOWN)
            self.assertIn("and 3 more (--json lists them all)", out.getvalue())

    def test_dream_counts_match_worklist_and_narrates(self):
        self.s.set_gist(self.s.store("x", "detail"), "x" * 450)   # a gist to tidy
        self._pair("the deploy script reads config from env",  # a merge pair
                   "the deploy script reads config from env always")
        rep = dream(self.s)
        c, work = rep["counts"], rep["work"]
        self.assertEqual(c["gists"], len(work["gists"]))
        self.assertEqual(c["merges"], len(work["merges"]))
        self.assertGreaterEqual(c["gists"], 1)
        self.assertEqual(c["merges"], 1)
        # every worklist category, not a hand-listed subset — this assertion
        # used to name five of them and passed only because the rest happened
        # to be empty in this fixture
        self.assertEqual(c["total"],
                         sum(v for k, v in c.items()
                             if k not in ("total", "woven")))
        self.assertEqual(c["topicless"], len(work["topicless"]))
        self.assertNotIn("nothing to reconcile", rep["narrative"])
        self.assertIn("dreaming", rep["narrative"])

    def test_dream_narrative_headlines_outdated_memories(self):
        # the orphaned-fix case: contradiction candidates lead the read-back
        msg = _dream_narrative({"last_consolidated": None},
                               {"contradictions": 2, "merges": 0, "associations": 0,
                                "distill": 0, "gists": 0, "total": 2})
        self.assertTrue(msg.split("surfaced ", 1)[1]
                        .startswith("2 possible outdated memories to reconcile"))

    def test_dream_finds_and_weaves_new_associations(self):
        # the generative half: a related, cross-kind, UNLINKED pair (cosine ~.67,
        # below the contradiction band) is proposed as a new connection.
        a = self.s.store("alpha beta gamma", kind="semantic")
        b = self.s.store("alpha beta delta", kind="reference")
        embed_memory(self.s, self.emb, a)
        embed_memory(self.s, self.emb, b)

        rep = dream(self.s)                          # propose only
        self.assertEqual(rep["counts"]["associations"], 1)
        self.assertEqual(rep["work"]["associations"][0]["ids"], [a, b])
        self.assertEqual(rep["counts"]["woven"], 0)
        self.assertIn("new connection", rep["narrative"])
        self.assertEqual(self.s.conn.execute(
            "SELECT count(*) c FROM memory_link").fetchone()["c"], 0)

        rep2 = dream(self.s, weave=True)             # make the link
        self.assertEqual(rep2["woven"], 1)
        self.assertIn("Wove 1 new connection", rep2["narrative"])
        woven = self.s.conn.execute(
            "SELECT related_id FROM memory_link WHERE memory_id=? AND relation='relates'",
            (a,)).fetchall()
        self.assertEqual([r["related_id"] for r in woven], [b])

        # idempotent: now linked, it is no longer re-proposed
        self.assertEqual(dream(self.s)["counts"]["associations"], 0)

    # ------------------------------------------ write-time supersede suggestion

    def test_suggestion_flags_same_kind_near_duplicate(self):
        a = self.s.store("the deploy script reads config from env", kind="semantic")
        embed_memory(self.s, self.emb, a)
        # a NEW memory under a different title that's nearly the same (not yet embedded)
        text = "the deploy script reads config from env always"
        b = self.s.store(text, kind="semantic")
        sug = supersede_suggestion(self.s, b, text, "semantic", embedder=self.emb)
        self.assertIsNotNone(sug)
        self.assertEqual(sug["id"], a)
        self.assertGreaterEqual(sug["cosine"], 0.88)

    def test_suggestion_none_when_unrelated(self):
        a = self.s.store("the chart renders with a blue axis", kind="semantic")
        embed_memory(self.s, self.emb, a)
        b = self.s.store("retry the upload on failure", kind="semantic")
        self.assertIsNone(supersede_suggestion(
            self.s, b, "retry the upload on failure", "semantic", embedder=self.emb))

    def test_suggestion_is_same_kind_only(self):
        a = self.s.store("the deploy script reads config from env", kind="reference")
        embed_memory(self.s, self.emb, a)
        text = "the deploy script reads config from env always"
        b = self.s.store(text, kind="semantic")  # near-dup but different kind
        self.assertIsNone(supersede_suggestion(
            self.s, b, text, "semantic", embedder=self.emb))

    def test_suggestion_none_without_embedder(self):
        self.assertIsNone(
            supersede_suggestion(self.s, 1, "anything", "semantic", embedder=None))

    def test_dream_refused_on_read_only_store(self):
        # consolidation is a maintenance op — a frozen (read-only) store refuses
        set_config(self.s, "frozen", "on")
        with self.assertRaises(FrozenStoreError):
            dream(self.s)

    def test_dream_done_reports_wake_summary(self):
        a = self.s.store("v1 of the fact", kind="semantic")
        b = self.s.store("v2 of the fact", kind="semantic")
        dream(self.s)               # opens the pass
        self.s.supersede(a, b)      # a reconciliation the AI applied DURING the pass
        rep = dream(self.s, done=True)
        self.assertEqual(rep["applied"]["reconciled"], 1)
        self.assertIn("woke", rep["narrative"])
        self.assertIn("reconciled", rep["narrative"])
        self.assertIsNotNone(status(self.s)["last_consolidated"])  # DUE clock reset

    def test_dream_done_nudges_remaining_heal_candidates(self):
        # closing a pass with an unreconciled pair still standing names it
        a, b = self._pair("the deploy script reads config from env",
                          "the deploy script reads config from env always")
        rep = dream(self.s, done=True)   # one-shot: nothing reconciled in-pass
        self.assertEqual(rep["applied"]["reconciled"], 0)
        self.assertIn("still need", rep["narrative"])
        self.assertIn("supersede", rep["narrative"])
        self.assertIn(f"#{a}", rep["narrative"])
        self.assertIn(f"#{b}", rep["narrative"])

    def test_dream_done_counts_only_this_pass_not_history(self):
        # supersedes from BEFORE the pass opened must NOT be counted as reconciled
        a = self.s.store("old fact", kind="semantic")
        b = self.s.store("new fact", kind="semantic")
        self.s.supersede(a, b)      # historical — happened before any dream
        rep = dream(self.s, done=True)   # one-shot pass: nothing reconciled in it
        self.assertEqual(rep["applied"], {"reconciled": 0, "woven": 0})
        self.assertIn("nothing needed changing", rep["narrative"])


# Fix A + B (2026-06-16): lifecycle-aware heal — an OLDER task memory closed by a
# NEWER closure memory. The #165->#166 case that resurfaced as still-open.
class TestResolutionHeal(unittest.TestCase):
    # subject words shared by both members so cosine clears RESOLUTION_COSINE;
    # the task/closure marker words give the supersede its direction
    TASK = ("TASKS to do: optimize the prefill performance and the token "
            "footprint report")
    CLOSE = ("optimize the prefill performance and the token footprint report "
             "shipped done")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = file_store(self.tmp.name)
        self.emb = FakeEmbedder()

    def tearDown(self):
        self.s.close()
        self.tmp.cleanup()

    def _task_then_close(self, task_kind="semantic", close_kind="episodic"):
        task = self.s.store(self.TASK, kind=task_kind)
        _age(self.s, task, 4)                       # the task is the OLDER memory
        close = self.s.store(self.CLOSE, kind=close_kind)
        embed_memory(self.s, self.emb, task)
        embed_memory(self.s, self.emb, close)
        return task, close

    def test_a_note_that_says_it_replaces_another_is_proposed(self):
        def said():
            return [(r["ids"], r.get("said")) for r in propose(self.s)["resolutions"]
                    if r.get("said")]
        old = self.s.store("the garden pump controller needs a google key")
        new = self.s.store(f"the garden pump controller needs no key. CORRECTS #{old}.")
        self.assertEqual(said(), [([old, new], f"CORRECTS #{old}")])
        # another store's number: the note here with that number is about something else
        other = self.s.store("violin strings were ordered")
        self.s.store(f"the kitchen lamp has a new switch, supersedes #{other}")
        self.assertEqual([p for p, _ in said()], [[old, new]])
        # a plain mention proposes nothing, and a settled pair is not proposed again
        self.s.store(f"garden pump controller: see also #{new}, key google")
        self.assertEqual(len(said()), 1)
        self.s.supersede(old, new)
        self.assertEqual(said(), [])

    def test_storing_a_said_replacement_tells_the_writer(self):
        import contextlib
        import io
        from fornixdb.adapters.mcp_server import FornixMCP
        from fornixdb.cli import main
        db = str(Path(self.tmp.name) / "t.db")

        def put(gist, *more):
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                self.assertEqual(main(["--db", db, "--no-shared", "store", "--gist", gist, *more]), 0)
            return self.s.conn.execute("SELECT max(id) FROM memory").fetchone()[0], err.getvalue()
        old, err = put("the garden pump controller needs a google key")
        self.assertNotIn("still counts as current", err)
        new, err = put(f"the garden pump controller needs no key. CORRECTS #{old}.")
        self.assertIn(f'it says "CORRECTS #{old}", but #{old} still counts as current', err)
        self.assertIn(f"`supersede {old} {new}`", err)
        self.assertIn(f"`link {new} {old} --relation refines`", err)
        # only a part changed: that answer settles the pair for consolidation too
        self.assertTrue(propose(self.s)["resolutions"])
        self.s.link(new, old, "refines")
        self.assertEqual(propose(self.s)["resolutions"], [])
        # a new edition under the same name has replaced it already
        first, _ = put("the garden pump controller runs at noon", "--name", "pump")
        _, err = put(f"the garden pump controller runs at dawn, replaces #{first}",
                     "--name", "pump")
        self.assertNotIn("still counts as current", err)
        here = FornixMCP(db, shared=False)
        try:
            said = here.remember("note", f"the garden pump controller needs a fuse, corrects #{new}")
            self.assertIn(f"#{new} still counts as current", said)
            self.assertIn("with relation `refines`", said)
            last = self.s.conn.execute("SELECT max(id) FROM memory").fetchone()[0]
            here.link(str(last), str(new), "refines")
            self.assertIn("refines", [ln["relation"] for ln in self.s.show(last)["links"]])
        finally:
            here.store.close()

    def test_a_said_replacement_is_shown_in_every_listing(self):
        import contextlib
        import io
        from fornixdb.adapters.mcp_server import FornixMCP
        from fornixdb.cli import main
        old = self.s.store("the garden pump controller needs a google key")
        self.s.store(f"the garden pump controller needs no key. CORRECTS #{old}.")
        db = str(Path(self.tmp.name) / "t.db")
        for cmd in (["dream"], ["consolidate", "propose"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                main(["--db", db, *cmd])
            self.assertIn(f'it says "CORRECTS #{old}"', out.getvalue())
        here = FornixMCP(db, shared=False)
        try:
            self.assertIn(f'it says "CORRECTS #{old}"', here.dream())
        finally:
            here.store.close()

    def test_resolution_proposed_with_old_to_new_direction(self):
        task, close = self._task_then_close()        # cross-kind sem -> epi (the #165/#166 shape)
        res = propose(self.s)["resolutions"]
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["ids"], [task, close])  # old -> new, direction settled

    def test_only_task_and_closure_pairs_are_compared(self):
        """Comparing every pair took minutes on a store of thousands."""
        task, close = self._task_then_close()
        for i in range(12):
            embed_memory(self.s, self.emb,
                         self.s.store(f"the chart axis renders blue number {i}"))
        with mock.patch.object(consolidate, "cosine", wraps=cosine) as compared:
            res = consolidate._resolution_scan(self.s, set())
        self.assertEqual([r["ids"] for r in res], [[task, close]])
        self.assertEqual(compared.call_count, 1)

    def test_equal_pairs_come_in_one_order(self):
        """At the cap a tie must not pick a different pair from run to run."""
        pairs = []
        for _ in range(3):
            pairs.append(list(self._task_then_close()))
        res = consolidate._resolution_scan(self.s, set())
        self.assertEqual(len({r["cosine"] for r in res}), 1)
        self.assertEqual([r["ids"] for r in res], sorted(r["ids"] for r in res))
        self.assertLessEqual({tuple(p) for p in pairs}, {tuple(r["ids"]) for r in res})

    def test_a_task_written_after_the_closure_is_not_closed_by_it(self):
        task, close = self._task_then_close()
        _age(self.s, close, 8)
        self.assertEqual(propose(self.s)["resolutions"], [])

    def test_no_resolution_without_closure_language(self):
        task = self.s.store(self.TASK, kind="semantic")
        _age(self.s, task, 4)
        # a NEWER memory on the same subject but NOT phrased as closure
        other = self.s.store("optimize the prefill performance and the token "
                             "footprint report notes", kind="episodic")
        embed_memory(self.s, self.emb, task)
        embed_memory(self.s, self.emb, other)
        self.assertEqual(propose(self.s)["resolutions"], [])

    def test_no_resolution_when_subjects_unrelated(self):
        task = self.s.store(self.TASK, kind="semantic")
        _age(self.s, task, 4)
        close = self.s.store("the chart axis renders blue done shipped",
                             kind="episodic")  # closure language, different subject
        embed_memory(self.s, self.emb, task)
        embed_memory(self.s, self.emb, close)
        self.assertEqual(propose(self.s)["resolutions"], [])

    def test_resolution_supersede_linked_pair_not_reproposed(self):
        task, close = self._task_then_close()
        self.s.supersede(task, close)
        self.assertEqual(propose(self.s)["resolutions"], [])

    def test_same_kind_resolution_wins_over_merge(self):
        # a same-kind task/closure near-duplicate would also be a 'merge'; the
        # resolution carries direction, so propose() drops it from merges
        task = self.s.store("task optimize prefill token footprint report "
                            "performance latency throughput", kind="semantic")
        _age(self.s, task, 4)
        close = self.s.store("done optimize prefill token footprint report "
                             "performance latency throughput", kind="semantic")
        embed_memory(self.s, self.emb, task)
        embed_memory(self.s, self.emb, close)
        work = propose(self.s)
        self.assertEqual([r["ids"] for r in work["resolutions"]], [[task, close]])
        self.assertNotIn({task, close}, [set(m["ids"]) for m in work["merges"]])

    def test_dream_counts_and_wake_nudge_name_the_resolution(self):
        task, close = self._task_then_close()
        rep = dream(self.s)
        self.assertEqual(rep["counts"]["resolutions"], 1)
        self.assertIn("settles", rep["narrative"].lower())
        # on wake, the remaining-heal nudge names the supersede with direction
        woke = dream(self.s, done=True)
        self.assertIn(f"old=#{task} new=#{close}", woke["narrative"])

    # ----------------------------------------- Fix B: write-time resolution nudge

    def test_write_time_nudge_flags_closing_an_open_task(self):
        task = self.s.store(self.TASK, kind="semantic")
        _age(self.s, task, 4)
        embed_memory(self.s, self.emb, task)
        # a NEW closure memory (cross-kind) — should be flagged as resolving #task
        close = self.s.store(self.CLOSE, kind="episodic")
        sug = supersede_suggestion(self.s, close, self.CLOSE, "episodic",
                                   embedder=self.emb)
        self.assertIsNotNone(sug)
        self.assertEqual(sug["id"], task)
        self.assertEqual(sug["reason"], "resolves")

    def _nudge_for(self, older_text, newer_text, link=False):
        older = self.s.store(older_text, kind="semantic")
        _age(self.s, older, 4)
        embed_memory(self.s, self.emb, older)
        newer = self.s.store(newer_text, kind="episodic")
        if link:
            self.s.conn.execute("INSERT INTO memory_link(memory_id, related_id, "
                                "relation) VALUES (?, ?, 'relates')", (newer, older))
        return older, supersede_suggestion(self.s, newer, newer_text, "episodic",
                                           embedder=self.emb)

    def test_write_time_negated_closure_is_not_a_closure(self):
        # field note 2026-12-14: "NOT fixed yet" was read as closing a task
        _, sug = self._nudge_for(
            self.TASK, "optimize the prefill performance and the token "
                       "footprint report: NOT fixed yet")
        self.assertIsNone(sug)

    def test_write_time_older_already_closed_is_not_an_open_task(self):
        _, sug = self._nudge_for(
            "FIXED the prefill performance and token footprint report; "
            "planned for the next release", self.CLOSE)
        self.assertIsNone(sug)

    TERSE = ("prefill footprint report todo", "prefill footprint report done")

    def test_write_time_needs_shared_subject_even_when_cosine_is_strong(self):
        self.assertGreaterEqual(cosine(*self.emb.embed(list(self.TERSE))),
                                RESOLUTION_STRONG_COSINE)
        # terse pairs score high on cosine alone; with no shared subject words
        # and no link the write-time note stays quiet...
        older, sug = self._nudge_for(*self.TERSE)
        self.assertIsNone(sug)
        # ...and an explicit link between the two is enough
        self.s.conn.execute("DELETE FROM memory")
        older, sug = self._nudge_for(*self.TERSE, link=True)
        self.assertIsNotNone(sug)
        self.assertEqual(sug["id"], older)

    def test_write_time_near_duplicate_still_reported(self):
        # the original same-kind near-dup nudge is unchanged, now tagged
        a = self.s.store("the deploy script reads config from env", kind="semantic")
        embed_memory(self.s, self.emb, a)
        text = "the deploy script reads config from env always"
        b = self.s.store(text, kind="semantic")
        sug = supersede_suggestion(self.s, b, text, "semantic", embedder=self.emb)
        self.assertEqual(sug["id"], a)
        self.assertEqual(sug["reason"], "near-duplicate")

    def test_write_time_no_nudge_for_plain_closure_text(self):
        # closure language but nothing task-like to resolve -> no suggestion
        close = self.s.store("the chart axis renders blue done shipped",
                             kind="episodic")
        embed_memory(self.s, self.emb, close)
        self.assertIsNone(supersede_suggestion(
            self.s, close, "the chart axis renders blue done shipped",
            "episodic", embedder=self.emb))

    # --------------------- precision: lifecycle words buried in a long body
    # The real false positive (2026-06-17): two LONG status/resume memories that
    # share a subject (cosine clears RESOLUTION_COSINE) but state NO task/closure
    # in their headline — "backlog"/"shipped" appear only deep in the body. A
    # status note that merely MENTIONS "shipped" is not a closure OF the other,
    # so neither scan may fire. The gates read the headline (gist + lede), not
    # the full text.
    SUBJECT = ("fornix roadmap operating levels memory cognition coupling "
               "project status overview design discussion notes section")

    def _two_long_status_memories(self):
        older = self.s.store(
            "fornix roadmap status notes one",                  # gist: no task word
            detail=self.SUBJECT + "\nremaining backlog federation aggregator tier")
        _age(self.s, older, 4)
        newer = self.s.store(
            "fornix roadmap status notes two",                  # gist: no closure word
            detail=self.SUBJECT + "\nshipped the parallel activation rung this time")
        embed_memory(self.s, self.emb, older)
        embed_memory(self.s, self.emb, newer)
        return older, newer

    def _chunk0(self, mid):
        row = self.s.conn.execute(
            "SELECT vector FROM embedding WHERE memory_id=? AND chunk=0", (mid,)).fetchone()
        return from_blob(row["vector"])

    def test_no_resolution_when_lifecycle_words_only_in_long_body(self):
        older, newer = self._two_long_status_memories()
        # the pair IS similar enough to be a candidate — so it is the headline
        # gate, not a weak cosine, that rejects it (guards the test's premise)
        self.assertGreaterEqual(
            cosine(self._chunk0(older), self._chunk0(newer)), RESOLUTION_COSINE)
        self.assertEqual(propose(self.s)["resolutions"], [])

    def test_write_time_no_nudge_when_closure_word_only_in_body(self):
        older, newer = self._two_long_status_memories()
        content = "fornix roadmap status notes two\n" + self.SUBJECT + \
                  "\nshipped the parallel activation rung this time"
        sug = supersede_suggestion(self.s, newer, content, "semantic",
                                   embedder=self.emb)
        self.assertIsNone(sug)

    # ------------------- what may take part in a lifecycle pair (store #721)
    # Live false positive, 2026-07-29: storing an unrelated session pickup
    # printed "looks like it CLOSES open task memory #661" — where #661 was a
    # STANDING OWNER DIRECTIVE ("do NOT write Python procedural geometry
    # generators"), which had tripped the task gate on "to add" inside the
    # owner's quoted words. Accepting that suggestion would have tombstoned a
    # live rule out of the corpus in one command.

    def test_standing_directive_is_not_a_closable_task(self):
        # feedback = a standing rule with no completion state; an episodic
        # closure on the same subject must NOT be offered as closing it
        task, close = self._task_then_close(task_kind="feedback",
                                            close_kind="episodic")
        self.assertEqual(propose(self.s)["resolutions"], [])

    def test_directive_may_still_be_closed_by_another_directive(self):
        # the real case the guard must preserve: a directive restated/broadened
        # by a LATER directive genuinely supersedes it
        task, close = self._task_then_close(task_kind="feedback",
                                            close_kind="feedback")
        res = propose(self.s)["resolutions"]
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["ids"], [task, close])

    def test_write_time_nudge_never_offers_to_close_a_directive(self):
        task = self.s.store(self.TASK, kind="feedback")
        _age(self.s, task, 4)
        embed_memory(self.s, self.emb, task)
        close = self.s.store(self.CLOSE, kind="episodic")
        self.assertIsNone(supersede_suggestion(self.s, close, self.CLOSE,
                                               "episodic", embedder=self.emb))

    # An auto-captured session row's headline is the USER'S OPENING REQUEST, not
    # a status the memory asserts: "tell me the next steps" reads as an open task
    # forever and "we just completed the paths" reads as its closure, so every
    # pick-up-the-project session appears to close every other one.

    def _transcript_row(self, text, kind="episodic"):
        return self.s.store(text, kind=kind, source="claude-code-transcript")

    def test_auto_captured_session_row_is_never_an_open_task(self):
        task = self._transcript_row(self.TASK)
        _age(self.s, task, 4)
        close = self.s.store(self.CLOSE, kind="episodic")
        embed_memory(self.s, self.emb, task)
        embed_memory(self.s, self.emb, close)
        self.assertEqual(propose(self.s)["resolutions"], [])

    def test_auto_captured_session_row_never_closes_anything(self):
        task = self.s.store(self.TASK, kind="semantic")
        _age(self.s, task, 4)
        close = self._transcript_row(self.CLOSE)
        embed_memory(self.s, self.emb, task)
        embed_memory(self.s, self.emb, close)
        self.assertEqual(propose(self.s)["resolutions"], [])

    def test_write_time_nudge_ignores_auto_captured_session_rows(self):
        task = self._transcript_row(self.TASK)
        _age(self.s, task, 4)
        embed_memory(self.s, self.emb, task)
        close = self.s.store(self.CLOSE, kind="episodic")
        self.assertIsNone(supersede_suggestion(self.s, close, self.CLOSE,
                                               "episodic", embedder=self.emb))

    # -------- weak-cosine pairs must also share subject words (2026-08-01)
    # Measured on the live store: false proposals sat at cosine 0.51-0.54 and
    # shared <=3 subject words, while genuinely-related pairs shared 6-18. A
    # promiscuous status memory otherwise reads as the closure of any older row
    # in the same project that happens to contain a task word.

    def test_weak_pair_without_shared_subject_is_not_proposed(self):
        older = self.s.store("TASKS to do: raise the install-default disk cap "
                             "for the machine budget ceiling", kind="semantic")
        _age(self.s, older, 4)
        newer = self.s.store("timeline recall window overflow bug FIXED and "
                             "shipped in the release", kind="episodic")
        embed_memory(self.s, self.emb, older)
        embed_memory(self.s, self.emb, newer)
        for pair in propose(self.s)["resolutions"]:
            self.assertNotEqual(pair["ids"], [older, newer])

    def test_strong_cosine_pair_needs_no_subject_overlap(self):
        # the guard applies only BELOW RESOLUTION_STRONG_COSINE: a terse, clearly
        # on-subject closure still resolves its task
        task, close = self._task_then_close()
        pair = propose(self.s)["resolutions"]
        self.assertEqual(len(pair), 1)
        self.assertEqual(pair[0]["ids"], [task, close])
        self.assertGreaterEqual(pair[0]["cosine"], RESOLUTION_STRONG_COSINE)

    def test_subject_words_ignore_lifecycle_vocabulary(self):
        # two memories both saying "shipped/done" share a status word, not a
        # subject — the overlap count must not be fooled by that
        self.assertEqual(
            _subject_words("shipped done completed the session task now"), set())
        self.assertEqual(
            _subject_words("the waterwheel axle clearance"),
            {"waterwheel", "axle", "clearance"})


# Reality check (2026-07-01): the dream verifies file-path claims against the
# world. Motivating case: the project's own design doc vanished in a disk
# reorg and its pointer memories sat stale for two weeks.
@unittest.skipIf(os.name == "nt", "path extraction reads POSIX-style paths "
                                   "(~/… and /Users/…); Windows paths are not "
                                   "scanned yet, and the anchor would land in "
                                   "the real home folder")
class TestRealityCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = file_store(self.tmp.name)
        # a real, existing anchor under HOME (the scan only judges home paths)
        self.home_dir = Path(os.path.expanduser("~")) / f".fornixdb_test_{os.getpid()}"
        self.home_dir.mkdir(exist_ok=True)
        self.existing = self.home_dir / "present.md"
        self.existing.write_text("here")
        self.missing = str(self.home_dir / "vanished" / "doc.md")

    def tearDown(self):
        self.existing.unlink(missing_ok=True)
        self.home_dir.rmdir()
        self.s.close()
        self.tmp.cleanup()

    def _flagged(self):
        from fornixdb.consolidate import _reality_scan
        return {(m["id"], m["path"]) for m in _reality_scan(self.s)}

    def test_missing_home_path_in_live_claim_is_flagged(self):
        mid = self.s.store(f"design doc lives at {self.missing}.", kind="reference")
        flagged = self._flagged()
        self.assertIn((mid, self.missing), flagged)   # trailing '.' stripped too

    def test_existing_path_and_episodic_history_are_not_flagged(self):
        self.s.store(f"the doc is at {self.existing}", kind="reference")
        self.s.store(f"Session: worked on {self.missing} all day",
                     kind="episodic")            # history, not a claim
        self.assertEqual(self._flagged(), set())

    def test_paths_outside_this_home_are_never_judged(self):
        self.s.store("PC copy at /Users/pcuser/definitely/not/here.md and "
                     "share at /Volumes/Relay/gone.md", kind="reference")
        self.assertEqual(self._flagged(), set())

    def test_space_in_segment_is_not_a_missing_path(self):
        # live false-positive class: "Test Cases/", "v1.4.0 Data/" — the match
        # truncates at the space; any existing space-extended candidate clears it
        spaced = self.home_dir / "With Space"
        spaced.mkdir()
        try:
            self.s.store(f"specs live at {spaced}/plan.md going forward",
                         kind="reference")
            self.s.store(f"screenshots under {self.home_dir}/v<X.Y.Z> dirs",
                         kind="reference")   # placeholder-truncated: unjudgeable
            self.assertEqual(self._flagged(), set())
        finally:
            spaced.rmdir()

    def test_two_spaces_in_one_segment_is_not_a_missing_path(self):
        # measured on a live store 2026-09-01: a Desktop file whose name held
        # two spaces was reported missing while it was sitting there, because
        # the candidate walk stopped after ONE space.
        spaced = self.home_dir / "Two Word Name"
        spaced.mkdir()
        try:
            self.s.store(f"the link file is {spaced}/note.md now", kind="reference")
            self.assertEqual(self._flagged(), set())
        finally:
            spaced.rmdir()

    def test_a_spaced_path_that_is_really_gone_is_still_flagged(self):
        # the widened walk must not turn the check off: a deleted
        # 'Something Name.app' has to keep reporting. This is the live case
        # that looked like a false positive and was not — the app really had
        # been deleted, and accepting it would have hidden a true flag.
        gone = str(self.home_dir / "Gone App.app")
        mid = self.s.store(f"the launcher at {gone} rebuilds the project",
                           kind="reference")
        self.assertEqual({m for m, _ in self._flagged()}, {mid})

    def test_reality_ok_tag_accepts_a_reviewed_flag(self):
        mid = self.s.store(f"historical mention of {self.missing}",
                           kind="reference")
        self.assertEqual({m for m, _ in self._flagged()}, {mid})
        self.s.tag(mid, "reality-ok")        # reviewed: accepted as historical
        self.assertEqual(self._flagged(), set())

    def test_unjudgeable_patterns_are_skipped(self):
        # each pattern produced live noise on the first run (2026-07-01)
        home = str(Path(os.path.expanduser("~")))
        self.s.store(f"elided {home}/dev/.../Test and template "
                     f"{home}/dev/backups/fornixdb_backup_ and ephemeral "
                     f"{home}/Library/Developer/CoreSimulator/Devices/X/data.csv",
                     kind="reference")
        self.assertEqual(self._flagged(), set())

    def test_propose_and_dream_carry_the_reality_section(self):
        mid = self.s.store(f"pointer to {self.missing}", kind="reference")
        work = propose(self.s)
        self.assertEqual([m["id"] for m in work["reality"]], [mid])
        rep = dream(self.s)
        self.assertEqual(rep["counts"]["reality"], 1)
        self.assertIn("missing file", rep["narrative"])


# distinct-ok (2026-07-03): a reviewed pair accepted as legitimately distinct
# (link a b distinct) stops re-appearing as merge/contradiction/resolution —
# the pair-level analogue of reality-ok/noise-ok.
class TestDistinctOk(unittest.TestCase):
    TASK = TestResolutionHeal.TASK
    CLOSE = TestResolutionHeal.CLOSE

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = file_store(self.tmp.name)
        self.emb = FakeEmbedder()

    def tearDown(self):
        self.s.close()
        self.tmp.cleanup()

    def _pair(self, g1, g2, kind="semantic"):
        a = self.s.store(g1, kind=kind)
        b = self.s.store(g2, kind=kind)
        embed_memory(self.s, self.emb, a)
        embed_memory(self.s, self.emb, b)
        return a, b

    def test_distinct_pair_not_reproposed_as_merge_or_contradiction(self):
        a, b = self._pair("the deploy script reads config from env",
                          "the deploy script reads config from env always")
        self.assertEqual(len(propose(self.s)["merges"]), 1)
        self.s.link(a, b, "distinct")
        work = propose(self.s)
        self.assertEqual(work["merges"], [])
        self.assertEqual(work["contradictions"], [])

    def test_a_partial_correction_is_settled_in_every_list(self):
        """Merging it would retire a note of which a part is still true."""
        a, b = self._pair("the deploy script reads config from env",
                          "the deploy script reads config from env always")
        self.assertEqual(len(propose(self.s)["merges"]), 1)
        self.s.link(b, a, "refines")
        work = propose(self.s)
        self.assertEqual((work["merges"], work["contradictions"]), ([], []))
        c, d = self._pair("alpha beta gamma delta one", "alpha beta gamma delta two")
        self.assertIn([c, d], [w["ids"] for w in propose(self.s)["contradictions"]])
        self.s.link(d, c, "refines")
        self.assertNotIn([c, d], [w["ids"] for w in propose(self.s)["contradictions"]])
        task = self.s.store(self.TASK, kind="semantic")
        _age(self.s, task, 4)
        close = self.s.store(self.CLOSE, kind="episodic")
        embed_memory(self.s, self.emb, task)
        embed_memory(self.s, self.emb, close)
        self.assertEqual(len(propose(self.s)["resolutions"]), 1)
        self.s.link(close, task, "refines")
        self.assertEqual(propose(self.s)["resolutions"], [])

    def test_distinct_accept_works_from_either_direction(self):
        a, b = self._pair("the deploy script reads config from env",
                          "the deploy script reads config from env always")
        self.s.link(b, a, "distinct")     # reversed side
        self.assertEqual(propose(self.s)["merges"], [])

    def test_distinct_pair_not_reproposed_as_resolution(self):
        task = self.s.store(self.TASK, kind="semantic")
        _age(self.s, task, 4)
        close = self.s.store(self.CLOSE, kind="episodic")
        embed_memory(self.s, self.emb, task)
        embed_memory(self.s, self.emb, close)
        self.assertEqual(len(propose(self.s)["resolutions"]), 1)
        self.s.link(task, close, "distinct")
        self.assertEqual(propose(self.s)["resolutions"], [])

    def test_wake_nudge_drops_accepted_pairs_and_names_the_accept(self):
        a, b = self._pair("the deploy script reads config from env",
                          "the deploy script reads config from env always")
        rep = dream(self.s, done=True)    # unreconciled pair -> nudged, with hint
        self.assertIn("--relation distinct", rep["narrative"])
        self.assertIn(f"#{a}", rep["narrative"])
        self.s.link(a, b, "distinct")
        rep = dream(self.s, done=True)    # accepted -> no nudge at all
        self.assertNotIn(f"#{a}", rep["narrative"])
        self.assertIn("nothing needed changing", rep["narrative"])

    def test_distinct_pair_not_proposed_as_association_either(self):
        a = self.s.store("alpha beta gamma", kind="semantic")
        b = self.s.store("alpha beta delta", kind="reference")
        embed_memory(self.s, self.emb, a)
        embed_memory(self.s, self.emb, b)
        self.s.link(a, b, "distinct")     # reviewed: related pair already settled
        self.assertEqual(propose(self.s)["associations"], [])


# Chronic push-noise (2026-07-03): the judgment half of the push-noise loop.
# effective_floor already QUIETS a pushed-but-never-used memory; the dream asks
# whether it should keep living (forget / reproject / accept via noise-ok).
class TestChronicNoise(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = file_store(self.tmp.name)
        set_config(self.s, "proactive_recall", "on")   # something is pushing

    def tearDown(self):
        self.s.close()
        self.tmp.cleanup()

    def _pushed(self, mid, times, referenced=0, helpful=0, pulls=0):
        self.s.conn.execute(
            "UPDATE memory SET surfaced_count=?, referenced_count=?, "
            "helpful_count=?, recall_count=? WHERE id=?",
            (times, referenced, helpful, pulls, mid))
        self.s.conn.commit()

    def test_pushed_never_used_is_proposed_with_pulls_reported(self):
        mid = self.s.store("wrong-project fact", kind="semantic", project="other")
        self._pushed(mid, CHRONIC_MIN_PUSHES, pulls=7)
        work = propose(self.s)
        self.assertEqual([m["id"] for m in work["chronic"]], [mid])
        entry = work["chronic"][0]
        self.assertEqual(entry["pushed"], CHRONIC_MIN_PUSHES)
        self.assertEqual(entry["pulls"], 7)   # reported, never an exemption
        self.assertEqual(entry["project"], "other")

    def test_nothing_is_blamed_for_being_listed_while_pushes_are_off(self):
        mid = self.s.store("a note every brief lists", kind="semantic")
        self._pushed(mid, 200)
        self.s.conn.execute("DELETE FROM meta WHERE key LIKE '%proactive_recall'")
        self.s.conn.commit()                            # as shipped: no dial set
        self.assertEqual(propose(self.s)["chronic"], [])
        set_config(self.s, "proactive_recall", "off")
        self.assertEqual(propose(self.s)["chronic"], [])
        for dial in ("rhythmic_recall", "parallel_recall"):
            set_config(self.s, dial, "on")
            self.assertEqual([m["id"] for m in propose(self.s)["chronic"]], [mid])
            set_config(self.s, dial, "off")

    def test_below_threshold_stays_with_the_floor_not_the_dream(self):
        mid = self.s.store("young noise", kind="semantic")
        self._pushed(mid, CHRONIC_MIN_PUSHES - 1)
        self.assertEqual(propose(self.s)["chronic"], [])

    def test_any_push_use_exempts(self):
        a = self.s.store("used via reference", kind="semantic")
        self._pushed(a, 10, referenced=1)
        b = self.s.store("used via endorsement", kind="semantic")
        self._pushed(b, 10, helpful=1)
        self.assertEqual(propose(self.s)["chronic"], [])

    def test_noise_ok_tag_accepts_a_reviewed_row(self):
        mid = self.s.store("legit but rarely relevant", kind="semantic")
        self._pushed(mid, 12)
        self.s.tag(mid, "noise-ok")
        self.assertEqual(propose(self.s)["chronic"], [])

    def test_superseded_row_not_proposed(self):
        old = self.s.store("v1", kind="semantic")
        new = self.s.store("v2", kind="semantic")
        self._pushed(old, 12)
        self.s.supersede(old, new)
        self.assertEqual(propose(self.s)["chronic"], [])

    def test_worst_offenders_first(self):
        a = self.s.store("noise a", kind="semantic")
        b = self.s.store("noise b", kind="semantic")
        self._pushed(a, 8)
        self._pushed(b, 16)
        self.assertEqual([m["id"] for m in propose(self.s)["chronic"]], [b, a])

    def test_dream_counts_and_narrative_carry_chronic(self):
        mid = self.s.store("chronic noise row", kind="semantic")
        self._pushed(mid, 9)
        rep = dream(self.s)
        self.assertEqual(rep["counts"]["chronic"], 1)
        self.assertIn("shown often but never used", rep["narrative"])


# Use-credit refresh at dream pass open (2026-07-03): the mechanical half —
# `usefulness-scan --apply` folded into the dream so the floor's credit side
# never goes stale and the chronic list above runs on current counts.
class TestUseCreditRefresh(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = file_store(self.tmp.name)
        self.transcripts = Path(self.tmp.name) / "transcripts"
        self.transcripts.mkdir()
        os.environ["FORNIXDB_TRANSCRIPTS"] = str(self.transcripts)

    def tearDown(self):
        os.environ["FORNIXDB_TRANSCRIPTS"] = "off"   # the module-wide default
        self.s.close()
        self.tmp.cleanup()

    def _transcript(self, mid, cite=True, name="s.jsonl"):
        import json
        lines = [{"type": "attachment",
                  "attachment": {"hookEvent": "UserPromptSubmit",
                                 "content": "[FornixDB · possibly-relevant past — …]\n"
                                            f"#{mid} some gist"}}]
        if cite:
            lines.append({"type": "assistant",
                          "message": {"content": [
                              {"type": "text",
                               "text": f"Per #{mid} we should branch first."}]}})
        (self.transcripts / name).write_text(
            "\n".join(json.dumps(x) for x in lines), encoding="utf-8")

    def test_dream_open_materializes_referenced_counts(self):
        mid = self.s.store("a useful pushed fact", kind="semantic")
        self._transcript(mid)
        rep = dream(self.s)
        self.assertEqual(rep["use_credit"]["credited"], 1)
        self.assertIn("use-credit", rep["narrative"])
        row = self.s.conn.execute(
            "SELECT referenced_count FROM memory WHERE id=?", (mid,)).fetchone()
        self.assertEqual(row["referenced_count"], 1)

    def test_refresh_runs_once_per_pass(self):
        mid = self.s.store("a useful pushed fact", kind="semantic")
        self._transcript(mid)
        self.assertIsNotNone(dream(self.s)["use_credit"])     # pass opens
        self._transcript(mid, name="s2.jsonl")                # new evidence
        rep2 = dream(self.s)                                  # same pass
        self.assertIsNone(rep2["use_credit"])                 # not rescanned
        row = self.s.conn.execute(
            "SELECT referenced_count FROM memory WHERE id=?", (mid,)).fetchone()
        self.assertEqual(row["referenced_count"], 1)
        dream(self.s, done=True)                              # wake closes it
        self.assertIsNotNone(dream(self.s)["use_credit"])     # next pass rescans
        row = self.s.conn.execute(
            "SELECT referenced_count FROM memory WHERE id=?", (mid,)).fetchone()
        self.assertEqual(row["referenced_count"], 2)

    def test_uncited_push_resets_to_zero_not_exempt(self):
        # absolute set: a stale credit from a prior apply is honestly cleared
        mid = self.s.store("pushed but ignored", kind="semantic")
        self.s.conn.execute(
            "UPDATE memory SET referenced_count=3 WHERE id=?", (mid,))
        self.s.conn.commit()
        self._transcript(mid, cite=False)
        dream(self.s)
        row = self.s.conn.execute(
            "SELECT referenced_count FROM memory WHERE id=?", (mid,)).fetchone()
        self.assertEqual(row["referenced_count"], 0)

    def test_config_off_skips(self):
        mid = self.s.store("a fact", kind="semantic")
        self._transcript(mid)
        set_config(self.s, "dream_use_credit", "off")
        self.assertIsNone(dream(self.s)["use_credit"])

    def test_env_off_skips(self):
        mid = self.s.store("a fact", kind="semantic")
        self._transcript(mid)
        os.environ["FORNIXDB_TRANSCRIPTS"] = "off"
        self.assertIsNone(dream(self.s)["use_credit"])

    def test_missing_transcripts_dir_skips_silently(self):
        os.environ["FORNIXDB_TRANSCRIPTS"] = str(self.transcripts / "nope")
        self.s.store("a fact", kind="semantic")
        self.assertIsNone(dream(self.s)["use_credit"])

    def test_no_pairing_means_no_scan(self):
        # ids collide across stores: a machine's transcripts carry the ids of
        # the store its hooks inject from, so crediting an UNPAIRED store would
        # write phantom counts (the cross-store pollution, 2026-07-03).
        # No env, no transcripts_path config -> the refresh must not run.
        mid = self.s.store("an innocent bystander", kind="semantic")
        self._transcript(mid)
        del os.environ["FORNIXDB_TRANSCRIPTS"]
        self.assertIsNone(dream(self.s)["use_credit"])
        row = self.s.conn.execute(
            "SELECT referenced_count FROM memory WHERE id=?", (mid,)).fetchone()
        self.assertEqual(row["referenced_count"], 0)

    def test_config_pairing_enables_the_scan(self):
        mid = self.s.store("a paired store's fact", kind="semantic")
        self._transcript(mid)
        del os.environ["FORNIXDB_TRANSCRIPTS"]
        set_config(self.s, "transcripts_path", str(self.transcripts))
        self.assertEqual(dream(self.s)["use_credit"]["credited"], 1)


# Re-projection in the dream (2026-07-03): the OTHER root of cross-project push
# noise — a wrong/missing label — surfaces in the same pass as the symptoms.
class TestReprojectInDream(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = file_store(self.tmp.name)
        # anchors: deliberately-stored, honestly-labeled, non-episodic
        self.s.store("Rendered the video clip with lipsync in comfyui render",
                     kind="reference", project="videos")
        self.s.store("Fixed the transfer conflict in monte carlo estimator income",
                     kind="reference", project="InventoryApp")
        # an UNSCOPED session whose content is plainly video work
        self.stray = self.s.store(
            "Session: come up to speed on video clip lipsync comfyui render",
            kind="episodic")

    def tearDown(self):
        self.s.close()
        self.tmp.cleanup()

    def test_unscoped_row_is_proposed(self):
        work = propose(self.s)
        entries = {m["id"]: m for m in work["reproject"]}
        self.assertIn(self.stray, entries)
        self.assertEqual(entries[self.stray]["proposed"], "videos")
        self.assertIsNone(entries[self.stray]["current"])

    def test_labeled_rows_are_trusted(self):
        # a specific, non-suspect label is evidence — never reconsidered
        labeled = self.s.store(
            "Session: video clip lipsync comfyui render again",
            kind="episodic", project="InventoryApp")
        self.assertNotIn(labeled,
                         {m["id"] for m in propose(self.s)["reproject"]})

    def test_dream_counts_and_narrative_carry_reproject(self):
        rep = dream(self.s)
        self.assertGreaterEqual(rep["counts"]["reproject"], 1)
        self.assertIn("re-project", rep["narrative"])


# Dial report (2026-07-03): sleep as self-review of the dials — telemetry read
# back as evidence-attached config PROPOSALS, never applied.
class TestDialReport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = file_store(self.tmp.name)

    def tearDown(self):
        self.s.close()
        self.tmp.cleanup()

    def _field_log(self, settled_shadow, settled_plain=0):
        import json
        beats = [{"settled": True, "emitted": [1], "dissent_shadow": 1, "ms": 5}
                 for _ in range(settled_shadow)]
        beats += [{"settled": True, "emitted": [1], "ms": 5}
                  for _ in range(settled_plain)]
        (Path(self.tmp.name) / "field_log.jsonl").write_text(
            "\n".join(json.dumps(b) for b in beats), encoding="utf-8")

    def _floor_log(self, rows):
        import json
        (Path(self.tmp.name) / "floor_log.jsonl").write_text(
            "\n".join(json.dumps({"decision": "surfaced", "id": i, "vec_cos": c})
                      for i, c in rows), encoding="utf-8")

    def _dials(self, **kw):
        return {d["dial"]: d for d in dial_report(self.s, **kw)}

    def test_dissent_shadow_evidence_proposes_dissent_on(self):
        self._field_log(DIAL_MIN_SHADOW)
        d = self._dials()
        self.assertIn("parallel_dissent", d)
        self.assertIn("minority report", d["parallel_dissent"]["evidence"])

    def test_thin_shadow_evidence_stays_silent(self):
        self._field_log(DIAL_MIN_SHADOW - 1)
        self.assertNotIn("parallel_dissent", self._dials())

    def test_dissent_already_on_stays_silent(self):
        set_config(self.s, "parallel_dissent", "on")
        self._field_log(DIAL_MIN_SHADOW + 5)
        self.assertNotIn("parallel_dissent", self._dials())

    def test_gate_readout_for_and_against(self):
        ch = {"L4": {"impressions": 100, "referenced": 20},
              "L5": {"impressions": 30, "referenced": 9}}      # 30% vs 20%
        d = self._dials(scan_channels=ch)
        self.assertIn("evidence FOR", d["parallel_recall"]["suggestion"])
        self.assertEqual(d["parallel_recall"]["current"], "off (default)")
        ch["L5"] = {"impressions": 30, "referenced": 3}        # 10% vs 20%
        d = self._dials(scan_channels=ch)
        self.assertIn("does not beat L4", d["parallel_recall"]["suggestion"])

    def test_gate_accruing_thin_l5(self):
        set_config(self.s, "parallel_recall", "on")
        ch = {"L4": {"impressions": 100, "referenced": 20},
              "L5": {"impressions": DIAL_MIN_IMPRESSIONS - 1, "referenced": 1}}
        d = self._dials(scan_channels=ch)
        self.assertIn("accruing", d["parallel_recall"]["suggestion"])

    def test_gate_silent_when_recall_off_and_no_l5(self):
        set_config(self.s, "parallel_recall", "off")  # explicit, same as the default
        ch = {"L4": {"impressions": 100, "referenced": 20}}
        self.assertNotIn("parallel_recall", self._dials(scan_channels=ch))

    def test_floor_clean_separation_suggests_a_floor(self):
        self._floor_log([(1, 0.8), (2, 0.75), (5, 0.5), (6, 0.45)])
        outcomes = {1: "useful", 2: "useful", 5: "noise", 6: "noise"}
        d = self._dials(scan_outcomes=outcomes)
        self.assertIn("push floor", d)
        self.assertIn("clean_separation", d["push floor"]["evidence"])

    def test_floor_silent_without_honest_outcomes(self):
        # never falls back to the inflated lifetime-recall proxy
        self._floor_log([(1, 0.8), (5, 0.5)])
        self.assertNotIn("push floor", self._dials())

    def test_floor_silent_when_cosines_overlap(self):
        self._floor_log([(1, 0.55), (2, 0.75), (5, 0.6), (6, 0.45)])
        outcomes = {1: "useful", 2: "useful", 5: "noise", 6: "noise"}
        self.assertNotIn("push floor", self._dials(scan_outcomes=outcomes))

    def test_dream_carries_dials_in_report_and_narrative(self):
        self._field_log(DIAL_MIN_SHADOW + 2)
        rep = dream(self.s)
        self.assertEqual([d["dial"] for d in rep["dials"]], ["parallel_dissent"])
        self.assertIn("dial suggestion", rep["narrative"])


if __name__ == "__main__":
    unittest.main()
