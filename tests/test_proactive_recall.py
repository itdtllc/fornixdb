import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import os
import tempfile
import unittest

from fornixdb.levels import set_rung  # push rungs ship off since 1.7.0
from pathlib import Path

os.environ["FORNIXDB_VECTORS"] = "off"  # deterministic: keyword recall, no model

from fornixdb.adapters.claude_code_recall import (HEADER, _format_block,
                                                  main, proactive_recall,
                                                  relevant_memories)
from fornixdb.adapters.native_memory import set_ingest_mode
from fornixdb.core import MemoryStore
from fornixdb.multistore import set_config
from fornixdb.proactive import _is_low_information


def _ep(gist):
    return {"kind": "episodic", "gist": gist}


class TestLowInformationFilter(unittest.TestCase):
    def test_pickup_opener_is_low_info(self):
        # the auto-capture scaffold + a pure navigation turn -> no real content
        for g in [
            "Session 2026-06-13 (1 user turns, branch ai-assistant): "
            "what are our next tasks",
            "Session 2026-06-25 (15 user turns, branch ai-assistant): "
            "Let's pick up where we left off and continue",
            "Session 2026-06-11 (22 user turns, branch ai-assistant): "
            "come up to speed on the project",
            "Chat 2026-06-12 (23 turns): Hello",
        ]:
            self.assertTrue(_is_low_information(_ep(g)), g)

    def test_opener_with_substance_is_kept(self):
        # an opener that ALSO states real work keeps its content words
        g = ("Session 2026-05-29 (23 user turns, branch master): I finished the "
             "video pipeline between the Mac and PC, lipsync and color matched")
        self.assertFalse(_is_low_information(_ep(g)))

    def test_topic_name_alone_is_not_enough(self):
        # naming the project but recording no outcome is still navigational
        g = ("Session 2026-06-19 (18 user turns, branch ai-assistant): "
             "come up to speed on FornixDB and make fixes")
        self.assertTrue(_is_low_information(_ep(g)))

    def test_non_episodic_never_low_info(self):
        # curated facts are exempt regardless of brevity
        self.assertFalse(_is_low_information(
            {"kind": "feedback", "gist": "come up to speed"}))

    def test_substantive_episodic_without_scaffold_kept(self):
        g = ("Video day: pause/resume added to segment chains; fought camera "
             "shake and eye drift in the render")
        self.assertFalse(_is_low_information(_ep(g)))

    def test_sense_captures_exempt_despite_brevity(self):
        # a 1-3-word caption is the modality's natural shape, not a greeting —
        # the word-count test used to exclude every percept from every push
        # path; the cosine floors are the relevance gate for these rows
        for gist in ("acoustic guitar", "whistling"):
            row = {"kind": "episodic", "gist": gist, "source": "senses:sound"}
            self.assertFalse(_is_low_information(row), gist)
        # same brevity WITHOUT the sense source stays filtered
        self.assertTrue(_is_low_information(_ep("acoustic guitar")))


def file_store(tmp):
    return MemoryStore(db_path=Path(tmp) / "t.db")


class TestProactiveRecall(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = file_store(self.tmp.name)
        set_rung(self.s, "L3")

    def tearDown(self):
        self.s.close()
        self.tmp.cleanup()

    PROMPT = "how does the deploy script read its configuration"

    def _seed(self, gist="the deploy script reads configuration from the env",
              **kw):
        return self.s.store(gist, gist, kind=kw.pop("kind", "semantic"), **kw)

    # --------------------------------------------------------- relevance gate

    def test_silence_when_nothing_relevant(self):
        # zero token overlap with PROMPT: keyword recall (vectors off in tests)
        # finds no anchor, so a relevant-floor miss is the same as silence
        self._seed("monte carlo simulation draws thousands of random samples")
        self.assertIsNone(proactive_recall(self.s, self.PROMPT, session_id="s1"))

    def test_low_info_episodic_opener_not_surfaced(self):
        # a bland session-opener gist ("Chat …: Hello") is noise to push even
        # though it keyword-matches — filtered from proactive surfacing, while a
        # real episodic summary on the same query still comes through
        self._seed("Chat 2026-06-12 (23 turns): Hello deploy", kind="episodic")
        rows = relevant_memories(self.s, "hello deploy script")
        self.assertEqual(rows, [])
        rich = self._seed("Chat 2026-06-12: the owner and I rewrote the deploy "
                          "script configuration loader", kind="episodic")
        rows = relevant_memories(self.s, "deploy script configuration")
        self.assertIn(rich, [r["id"] for r in rows])

    def test_block_surfaced_for_a_relevant_prompt(self):
        mid = self._seed()
        block = proactive_recall(self.s, self.PROMPT, session_id="s1")
        self.assertIsNotNone(block)
        self.assertIn(HEADER, block)
        self.assertIn(f"#{mid}", block)

    def test_floor_filters_low_cosine_rows(self):
        # stub recall to exercise the vector floor deterministically
        self.s.recall = lambda *a, **k: [
            {"id": 1, "kind": "semantic", "gist": "strong", "vec_cos": 0.55},
            {"id": 2, "kind": "semantic", "gist": "weak", "vec_cos": 0.10}]
        out = relevant_memories(self.s, "x", floor=0.30)
        self.assertEqual([r["id"] for r in out], [1])

    def test_keyword_anchor_rows_pass_without_vectors(self):
        # no vec_cos (keyword-only recall) is a literal token anchor — trusted
        self.s.recall = lambda *a, **k: [
            {"id": 9, "kind": "semantic", "gist": "anchor", "vec_cos": None}]
        self.assertEqual([r["id"] for r in relevant_memories(self.s, "x")], [9])

    def test_keyword_anchor_dropped_when_vectors_on(self):
        # but with vectors ACTIVE, a row that returned no cosine couldn't clear
        # the vector noise floor — it's a weak keyword coincidence, not a real
        # match. Pushing it unsolicited is the wrong-project leak; drop it.
        self.s._resolve_embedder = lambda *a, **k: object()  # vectors "on"
        self.s.recall = lambda *a, **k: [
            {"id": 9, "kind": "semantic", "gist": "keyword coincidence",
             "vec_cos": None}]
        self.assertEqual(relevant_memories(self.s, "x"), [])

    def test_default_floor_is_stricter_than_explicit_recall(self):
        # unsolicited push gates higher than an explicit pull: the default floor
        # (PROACTIVE_RECALL_COS) drops a moderate 0.40 match that the looser
        # explicit-recall include floor (RECALL_ANSWER_COS = 0.30) would admit.
        from fornixdb.core import PROACTIVE_RECALL_COS, RECALL_ANSWER_COS
        self.assertGreater(PROACTIVE_RECALL_COS, RECALL_ANSWER_COS)
        self.s._resolve_embedder = lambda *a, **k: object()  # vectors "on"
        self.s.recall = lambda *a, **k: [
            {"id": 1, "kind": "semantic", "gist": "moderate", "vec_cos": 0.40},
            {"id": 2, "kind": "semantic", "gist": "strong", "vec_cos": 0.50}]
        self.assertEqual([r["id"] for r in relevant_memories(self.s, "x")], [2])

    # ----------------------------------------------------- floor instrumentation

    def test_floor_log_records_each_candidate_cosine(self):
        # `config floor_log on`: every candidate evaluated at the floor is logged to
        # floor_log.jsonl BESIDE the store, with its cosine, the floor it was tested
        # against, and the decision — the below-floor near-miss too, not just what
        # surfaced. No env var anywhere.
        import json
        set_config(self.s, "floor_log", "on")
        log = Path(self.tmp.name) / "floor_log.jsonl"   # derived beside t.db
        self.s.recall = lambda *a, **k: [
            {"id": 1, "kind": "semantic", "gist": "strong hit", "vec_cos": 0.55},
            {"id": 2, "kind": "semantic", "gist": "near miss", "vec_cos": 0.10}]
        out = relevant_memories(self.s, "deploy config", floor=0.30, channel="L4")
        self.assertEqual([r["id"] for r in out], [1])
        by_id = {r["id"]: r for r in
                 (json.loads(x) for x in log.read_text().splitlines())}
        self.assertEqual(by_id[1]["decision"], "surfaced")
        self.assertEqual(by_id[1]["vec_cos"], 0.55)
        self.assertEqual(by_id[1]["channel"], "L4")
        self.assertEqual(by_id[1]["base_floor"], 0.30)
        self.assertGreaterEqual(by_id[1]["vec_cos"], by_id[1]["eff_floor"])
        self.assertEqual(by_id[2]["decision"], "below_floor")
        self.assertLess(by_id[2]["vec_cos"], by_id[2]["eff_floor"])

    def test_floor_log_is_noop_when_config_off(self):
        # default is off: no file is written
        log = Path(self.tmp.name) / "floor_log.jsonl"
        self.s.recall = lambda *a, **k: [
            {"id": 1, "kind": "semantic", "gist": "x", "vec_cos": 0.9}]
        relevant_memories(self.s, "x", floor=0.30)
        self.assertFalse(log.exists())

    # ------------------------------------------------------------ budget / form

    def test_limit_caps_injected_rows(self):
        for i in range(5):
            self._seed(f"the deploy script reads configuration variant {i}")
        block = proactive_recall(self.s, self.PROMPT, session_id="s1", limit=3)
        # at most 3 MEMORY lines (the header and the once-per-session write-back
        # hint are not memories and are not what `limit` caps)
        rows = [l for l in block.splitlines() if l.startswith("#")]
        self.assertLessEqual(len(rows), 3)

    def test_provenance_flag_on_auto_captured(self):
        self._seed("the deploy script configuration session notes",
                   kind="episodic", source="claude-code-transcript")
        block = proactive_recall(self.s, self.PROMPT, session_id="s1")
        self.assertIn("[auto-captured]", block)

    def test_format_block_drops_trailing_lines_over_budget(self):
        rows = [{"id": i, "kind": "semantic", "gist": "g" * 100} for i in range(5)]
        block = _format_block(rows, max_chars=len(HEADER) + 130)
        self.assertLessEqual(len(block), len(HEADER) + 130)
        self.assertIn(HEADER, block)

    # --------------------------------------------------------------- switches

    def test_trivial_prompt_skipped(self):
        self._seed()
        self.assertIsNone(proactive_recall(self.s, "ok", session_id="s1"))

    def test_explicit_mode_disables_injection(self):
        self._seed()
        set_ingest_mode(self.s, "explicit")
        self.assertIsNone(proactive_recall(self.s, self.PROMPT, session_id="s1"))

    def test_config_switch_disables_injection(self):
        self._seed()
        set_config(self.s, "proactive_recall", "off")
        out = proactive_recall(self.s, self.PROMPT, session_id="s1")
        # no memory is pushed — only the once-per-session write-back hint
        self.assertNotIn(HEADER, out)
        self.assertNotIn("deploy script", out)
        self.assertIn("WRITABLE", out)
        self.assertIsNone(proactive_recall(self.s, self.PROMPT, session_id="s1"))
        set_config(self.s, "writeback_hint", "off")
        self.assertIsNone(proactive_recall(self.s, self.PROMPT, session_id="s2"))

    # ----------------------------------------------------- cross-turn dedup

    def test_same_memory_not_reinjected_within_session(self):
        self._seed()
        first = proactive_recall(self.s, self.PROMPT, session_id="s1")
        self.assertIsNotNone(first)
        # same prompt, same session: the only hit was already injected -> silence
        second = proactive_recall(self.s, self.PROMPT, session_id="s1")
        self.assertIsNone(second)
        # a DIFFERENT session starts fresh
        self.assertIsNotNone(proactive_recall(self.s, self.PROMPT, session_id="s2"))

    # ------------------------------------------- write-back hint (store #675)
    # Without it, a host with no MCP server registered gives the agent nothing
    # but the injected block — and a capable agent concluded, confidently and
    # wrongly, that the store was read-only and it could not record anything.

    def test_first_block_of_a_session_says_how_to_write_back(self):
        self._seed()
        block = proactive_recall(self.s, self.PROMPT, session_id="s1")
        self.assertIn("WRITABLE", block)
        self.assertIn("-m fornixdb", block)
        self.assertIn("store --gist", block)

    def test_write_back_hint_is_sent_only_once_per_session(self):
        self._seed()
        self._seed("the backup rotation keeps seven daily archives")
        # limit=1 so the second memory is left for the next turn (both would
        # otherwise be injected at once and cross-turn dedup would silence it)
        first = proactive_recall(self.s, self.PROMPT, session_id="s1", limit=1)
        self.assertIn("WRITABLE", first)
        # a later turn in the SAME session, surfacing a DIFFERENT memory, must
        # not pay for the hint again — the agent already has it in context
        second = proactive_recall(
            self.s, "how many daily archives does the backup rotation keep",
            session_id="s1")
        self.assertIsNotNone(second)
        self.assertNotIn("WRITABLE", second)
        # a NEW session is a new agent with no context — it gets told again
        self.assertIn("WRITABLE",
                      proactive_recall(self.s, self.PROMPT, session_id="s2"))

    def test_write_back_hint_names_the_capture_mode(self):
        self._seed()
        for mode in ("explicit", "suggest", "auto"):
            set_config(self.s, "capture_mode", mode)
            block = proactive_recall(self.s, self.PROMPT, session_id=mode)
            self.assertIn(f"capture mode: {mode}", block)

    def test_pull_only_still_tells_a_cli_host_it_can_write(self):
        # the 1.7.0 default: no pushed block, so the hint must stand alone — a
        # host with no MCP server otherwise never learns it can write, nor the
        # owner's capture mode
        set_rung(self.s, "L2")
        set_config(self.s, "capture_mode", "auto")
        first = proactive_recall(self.s, "ok", session_id="s1")
        self.assertIn("WRITABLE", first)
        self.assertIn("capture mode: auto", first)
        self.assertIn("store --gist", first)
        self.assertIsNone(proactive_recall(self.s, self.PROMPT, session_id="s1"))
        # session-less callers are skipped rather than told every turn
        self.assertIsNone(proactive_recall(self.s, self.PROMPT))

    def test_write_back_hint_can_be_switched_off(self):
        self._seed()
        set_config(self.s, "writeback_hint", "off")
        block = proactive_recall(self.s, self.PROMPT, session_id="s1")
        self.assertIsNotNone(block)
        self.assertNotIn("WRITABLE", block)

    # ------------------------------------------------------------------ main

    def test_main_reads_stdin_and_prints_block(self):
        import io
        import json
        from contextlib import redirect_stdout
        mid = self._seed()
        payload = json.dumps({"prompt": self.PROMPT, "session_id": "s1"})
        buf = io.StringIO()
        # main opens its own store from --db; point it at ours
        argv = ["--db", str(Path(self.tmp.name) / "t.db")]
        import sys
        old_stdin = sys.stdin
        sys.stdin = io.StringIO(payload)
        try:
            with redirect_stdout(buf):
                rc = main(argv)
        finally:
            sys.stdin = old_stdin
        self.assertEqual(rc, 0)
        self.assertIn(f"#{mid}", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
