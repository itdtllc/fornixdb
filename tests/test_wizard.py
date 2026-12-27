"""Interactive configuration wizard: scripted-input drive of `fornixdb
configure` — review-and-confirm timing, cumulative ladder, frozen handling."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fornixdb import cli, levels, wizard
from fornixdb.core import MemoryStore
from fornixdb.multistore import capture_mode, get_config, set_config


class _Script:
    """Feeds canned answers to `ask`; records everything printed."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.log: list[str] = []

    def ask(self, prompt=""):
        self.log.append(prompt)
        return self.answers.pop(0)

    def out(self, *parts):
        self.log.append(" ".join(str(p) for p in parts))

    def text(self) -> str:
        return "\n".join(self.log)


class WizardCase(unittest.TestCase):
    def setUp(self):
        self.s = MemoryStore(db_path=":memory:")
        # the prompt scripts below were written against an L5 store; a fresh
        # store has been pull-only (L2) since 1.7.0 — see TestFreshStoreWizard
        levels.set_rung(self.s, "L5")

    def tearDown(self):
        self.s.close()

    def _run(self, *answers):
        sc = _Script(*answers)
        res = wizard.run_configure(self.s, ask=sc.ask, out=sc.out, db_label="x")
        return res, sc

    # this store sits at L5 with capture=auto; the build prompts are
    # rung, dissent (asked at L5), capture-style, session, vectors, ingest,
    # budget (no policy when off), floor-log, transcripts-path, then the
    # MCP-tools mode (keep/minimal/custom)

    def test_keep_everything_writes_nothing(self):
        res, _ = self._run("", "", "", "", "", "", "", "", "", "")  # all kept, no confirm
        self.assertEqual(res["applied"], [])
        self.assertFalse(res["aborted"])
        self.assertEqual(levels.current_rung(self.s)[0], "L5")

    def test_lower_rung_and_confirm(self):
        res, _ = self._run("L3", "", "", "", "", "", "", "", "", "y")
        self.assertIn("operating_level", res["applied"])
        self.assertEqual(levels.current_rung(self.s)[0], "L3")
        self.assertFalse(levels.is_on(self.s, "L4"))

    def test_l5_offered_and_asks_dissent(self):
        # at the L5 default rung the dissent question appears; turning it on:
        # rung, dissent, capture, session, vectors, ingest, budget, floor-log,
        # tools, confirm
        res, sc = self._run("", "on", "", "", "", "", "", "", "", "", "y")
        self.assertIn("parallel_dissent", res["applied"])
        self.assertEqual(levels.current_rung(self.s)[0], "L5")
        self.assertTrue(levels.is_on(self.s, "L5"))
        self.assertEqual(get_config(self.s, "parallel_dissent"), "on")
        self.assertIn("dissent", sc.text())

    def test_below_l5_never_asks_dissent(self):
        # stepping down to L4 drops the dissent ask: rung, capture, session,
        # vectors, ingest, budget, floor-log, tools, confirm
        res, sc = self._run("L4", "", "", "", "", "", "", "", "", "y")
        self.assertIn("operating_level", res["applied"])
        self.assertNotIn("dissent", sc.text())
        self.assertEqual(levels.current_rung(self.s)[0], "L4")
        self.assertTrue(levels.is_on(self.s, "L3"))

    def test_decline_at_confirm_writes_nothing(self):
        res, _ = self._run("", "", "suggest", "", "", "", "", "", "", "", "n")
        self.assertTrue(res["aborted"])
        self.assertEqual(res["applied"], [])
        self.assertEqual(capture_mode(self.s), "auto")  # unchanged

    def test_change_capture_flavor(self):
        res, _ = self._run("", "", "suggest", "", "", "", "", "", "", "", "y")
        self.assertEqual(capture_mode(self.s), "suggest")
        self.assertEqual(levels.current_rung(self.s)[0], "L5")  # rung untouched

    def test_drop_to_l1_skips_capture_flavor(self):
        # rung, session, vectors, ingest, budget, floor-log, tools, confirm — NO capture ask
        res, sc = self._run("L1", "", "", "", "", "", "", "", "y")
        self.assertEqual(levels.current_rung(self.s)[0], "L1")
        self.assertEqual(capture_mode(self.s), "explicit")  # L2 off
        self.assertNotIn("capture style", sc.text())

    def test_set_budget_then_policy(self):
        res, _ = self._run("", "", "", "", "", "", "1000", "prune", "", "", "", "y")
        self.assertEqual(get_config(self.s, "disk_budget_mb"), "1000")
        self.assertEqual(get_config(self.s, "budget_policy"), "prune")

    def test_the_policy_shown_is_the_one_that_applies(self):
        from fornixdb.budget import policy
        _, sc = self._run("", "", "", "", "", "", "1000", "", "", "", "", "y")
        self.assertIn("at the cap (prune/freeze) [freeze]", sc.text())
        self.assertEqual(policy(self.s), "freeze")

    def test_reprompt_on_invalid_then_accept(self):
        # invalid rung 'L9' re-prompts, then 'L2' accepted; L2 still asks
        # capture-style: rung(x2), capture, session, vectors, ingest, budget,
        # floor-log, tools, confirm
        res, sc = self._run("L9", "L2", "", "", "", "", "", "", "", "", "y")
        self.assertEqual(levels.current_rung(self.s)[0], "L2")
        self.assertIn("not one of", sc.text())

    def test_tools_minimal_disables_optionals(self):
        from fornixdb.adapters.mcp_server import tools_disabled
        res, _ = self._run("", "", "", "", "", "", "", "", "", "minimal", "y")
        self.assertTrue(res["applied"])              # tool:* entries applied
        disabled = set(tools_disabled(self.s))
        self.assertTrue(disabled)                    # some optional tools off
        self.assertNotIn("recall_memory", disabled)  # core never disabled

    def test_enable_floor_log(self):
        # keep rung/dissent/capture/session/vectors/ingest/budget, turn floor-log
        # ON, keep tools, confirm
        res, _ = self._run("", "", "", "", "", "", "", "on", "", "", "y")
        self.assertIn("floor_log", res["applied"])
        self.assertEqual(get_config(self.s, "floor_log"), "on")

    def test_set_transcripts_path_reprompts_on_bad_dir(self):
        # keep rung/dissent/capture/session/vectors/ingest/budget/floor-log,
        # then a nonexistent dir re-prompts, a real one is accepted; keep tools
        with tempfile.TemporaryDirectory() as td:
            res, sc = self._run("", "", "", "", "", "", "", "",
                                "/no/such/dir/zzz", td, "", "y")
            self.assertIn("transcripts_path", res["applied"])
            self.assertEqual(get_config(self.s, "transcripts_path"), td)
            self.assertIn("not an existing directory", sc.text())
            self.assertIn("ids collide", sc.text())  # the cross-store caution

    def test_transcripts_path_off_clears(self):
        with tempfile.TemporaryDirectory() as td:
            set_config(self.s, "transcripts_path", td)
            res, _ = self._run("", "", "", "", "", "", "", "", "off", "", "y")
            self.assertIn("transcripts_path", res["applied"])
            self.assertEqual(get_config(self.s, "transcripts_path") or "", "")

    def test_frozen_decline_leaves_store_frozen(self):
        set_config(self.s, "frozen", "on")
        res, _ = self._run("n")  # decline unfreeze
        self.assertTrue(res["aborted"])
        self.assertTrue(self.s.frozen())

    def test_frozen_accept_unfreezes_then_runs(self):
        set_config(self.s, "frozen", "on")
        res, _ = self._run("y", "", "", "", "", "", "", "", "", "", "")  # unfreeze, keep all
        self.assertFalse(self.s.frozen())
        self.assertFalse(res["aborted"])


class ResolveConfigureStoreCase(unittest.TestCase):
    """`fornix-config` runs with no args; resolve_configure_store picks which
    registered store to configure (asking only when there is more than one)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.artist = self.dir / "fornix-artist.db"
        self.memory = self.dir / "fornix-memory.db"
        for p in (self.artist, self.memory):
            MemoryStore(db_path=str(p)).close()  # materialize real store files
        self.reg = self.dir / "fornix-stores.json"
        self._env = {k: os.environ.get(k) for k in
                     ("FORNIXDB_REGISTRY", "FORNIXDB_SHARED_DB", "FORNIXDB_DB")}
        os.environ["FORNIXDB_REGISTRY"] = str(self.reg)
        # a shared-tier path the registry will list but the picker must exclude
        os.environ["FORNIXDB_SHARED_DB"] = str(self.dir / "fornix-shared.db")
        os.environ.pop("FORNIXDB_DB", None)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _write_registry(self, *paths):
        self.reg.write_text(json.dumps([str(p) for p in paths]))

    def test_explicit_db_is_respected(self):
        self._write_registry(self.artist, self.memory)
        args = SimpleNamespace(db="chosen.db", cmd="configure")
        cli.resolve_configure_store(args, ask=self._fail_ask, out=lambda *_: None)
        self.assertEqual(args.db, "chosen.db")

    def test_single_store_auto_selected_without_prompt(self):
        self._write_registry(self.memory)
        args = SimpleNamespace(db=None, cmd="configure")
        cli.resolve_configure_store(args, ask=self._fail_ask, out=lambda *_: None)
        self.assertEqual(Path(args.db), self.memory)

    def test_shared_tier_excluded_from_candidates(self):
        shared = Path(os.environ["FORNIXDB_SHARED_DB"])
        MemoryStore(db_path=str(shared)).close()
        self._write_registry(self.memory, shared)  # only memory is a consumer store
        args = SimpleNamespace(db=None, cmd="configure")
        cli.resolve_configure_store(args, ask=self._fail_ask, out=lambda *_: None)
        self.assertEqual(Path(args.db), self.memory)

    def test_multiple_stores_prompts_and_picks(self):
        self._write_registry(self.artist, self.memory)  # 1) artist 2) memory
        args = SimpleNamespace(db=None, cmd="configure")
        cli.resolve_configure_store(args, ask=lambda *_: "2", out=lambda *_: None)
        self.assertEqual(Path(args.db), self.memory)

    def test_no_registry_leaves_db_none(self):
        os.environ.pop("FORNIXDB_REGISTRY", None)
        os.environ["FORNIXDB_REGISTRY"] = str(self.dir / "absent.json")
        args = SimpleNamespace(db=None, cmd="configure")
        cli.resolve_configure_store(args, ask=self._fail_ask, out=lambda *_: None)
        self.assertIsNone(args.db)

    @staticmethod
    def _fail_ask(*_a, **_k):
        raise AssertionError("should not prompt")



class TestFreshStoreWizard(unittest.TestCase):
    """A fresh store is pull-only (L2): keeping everything leaves it there and
    never asks the L5-only dissent question."""

    def test_keep_everything_stays_pull_only(self):
        s = MemoryStore(db_path=":memory:")
        try:
            sc = _Script(*[""] * 12)
            res = wizard.run_configure(s, ask=sc.ask, out=sc.out, db_label="x")
            self.assertEqual(res["applied"], [])
            self.assertEqual(levels.current_rung(s)[0], "L2")
            self.assertNotIn("dissent", sc.text())
        finally:
            s.close()

if __name__ == "__main__":
    unittest.main()


class TestWizardSyncStep(unittest.TestCase):
    """The optional sync step: asked only for a real store file, keeps the
    current state on Enter, and turns sync on/off exactly as `sync set/off`."""

    def setUp(self):
        import os, tempfile
        from pathlib import Path
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self._env = {k: os.environ.get(k) for k in ("FORNIXDB_SYNC_CONFIG", "FORNIXDB_SYNC")}
        os.environ["FORNIXDB_SYNC_CONFIG"] = str(d / "sync.json")
        os.environ.pop("FORNIXDB_SYNC", None)
        self.db = d / "fornix.db"
        self.s = MemoryStore(db_path=str(self.db))
        self.tok = d / "t.token"
        self.tok.write_text("tok-123\n")

    def tearDown(self):
        import os
        self.s.close()
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _plan(self, *answers):
        sc = _Script(*answers)
        wizard._sync_step(plan := [], self.s, sc.ask, sc.out, self.db)
        return plan, sc

    def test_enter_keeps_local_only(self):
        plan, _ = self._plan("")
        self.assertEqual(plan, [])

    def test_url_and_token_turn_sync_on_then_off(self):
        from fornixdb import sync as sy
        plan, _ = self._plan("https://memory.example.com/mcp", str(self.tok), "", "")
        self.assertEqual([(c["label"], c["new"]) for c in plan],
                         [("sync", "https://memory.example.com (push)")])
        plan[0]["apply"]()
        self.assertEqual(sy.load(self.db)["url"], "https://memory.example.com")
        self.assertTrue(sy.has_journal(self.s.conn))
        self.assertEqual(sy.mode(sy.load(self.db)), "push")
        self.assertTrue(sy.auto_inbox(sy.load(self.db)))
        self.assertEqual(self._plan("", "", "")[0], [])        # Enter throughout: kept
        plan, _ = self._plan("", "both")                       # only the mode
        self.assertEqual([(c["label"], c["old"], c["new"]) for c in plan],
                         [("sync mode", "push", "both")])
        plan[0]["apply"]()
        self.assertEqual(sy.mode(sy.load(self.db)), "both")
        self.assertEqual(sy.load(self.db)["token"], "tok-123")
        plan, _ = self._plan("off")
        plan[0]["apply"]()
        self.assertIsNone(sy.load(self.db))
        self.assertFalse(sy.has_journal(self.s.conn))

    def test_notes_for_this_computer_turn_off_and_on(self):
        from fornixdb import sync as sy
        plan, _ = self._plan("https://memory.example.com", str(self.tok), "", "off")
        for c in plan:
            c["apply"]()
        self.assertIs(sy.load(self.db)["inbox"], False)
        self.assertEqual(self._plan("", "", "")[0], [])        # stays off
        for answers in (("", "both"), ("", "push", "")):       # through two-way and back
            for c in self._plan(*answers)[0]:
                c["apply"]()
        self.assertIs(sy.load(self.db)["inbox"], False)
        plan, _ = self._plan("", "", "on")
        plan[0]["apply"]()
        cfg = sy.load(self.db)
        self.assertTrue(sy.auto_inbox(cfg))
        self.assertEqual((cfg["url"], cfg["token"]), ("https://memory.example.com", "tok-123"))

    def test_an_inbox_set_by_hand_is_kept(self):
        from fornixdb import sync as sy
        sy.save(self.db, "https://memory.example.com", "tok-123", inbox={"topics": ["for-me"]})
        self.assertEqual(self._plan("", "", "")[0], [])
        self.assertEqual(sy.inbox(sy.load(self.db))["topics"], ["for-me"])

    def test_plain_http_off_box_is_refused_and_asked_again(self):
        plan, sc = self._plan("http://memory.example.com", "")
        self.assertEqual(plan, [])
        self.assertIn("insecure-lan", sc.text())

    def test_background_timer_off_at_setup_and_back_on(self):
        import os
        from unittest import mock
        from fornixdb import sync as sy, timer as tm
        with mock.patch.dict(os.environ, {"FORNIXDB_TIMER": ""}), \
                mock.patch.object(tm, "remove", return_value=False) as rm, \
                mock.patch.object(tm, "ensure", return_value="set up") as en:
            # a new setup: URL, token, mode, notes, then "off" for the timer
            plan, sc = self._plan("https://memory.example.com", str(self.tok), "", "", "off")
            self.assertIn("quiet sync every 10 minutes", sc.text())
            self.assertEqual([(c["label"], c["new"]) for c in plan][-1],
                             ("background timer", "off"))
            for c in plan:
                c["apply"]()
            self.assertTrue(tm.turned_off(self.s.conn))
            rm.assert_called_once()
            self.assertEqual(self._plan("", "", "", "")[0], [])   # Enter keeps it off
            plan, _ = self._plan("", "", "", "on")
            self.assertEqual([(c["label"], c["old"], c["new"]) for c in plan],
                             [("background timer", "off", "on")])
            plan[0]["apply"]()
            self.assertFalse(tm.turned_off(self.s.conn))
            en.assert_called_once()
            self.assertEqual(sy.load(self.db)["url"], "https://memory.example.com")

    def test_background_timer_blocked_by_the_environment_is_not_asked(self):
        from fornixdb import sync as sy
        sy.save(self.db, "https://memory.example.com", "tok-123")
        plan, sc = self._plan("", "", "")          # no answer left for a timer question
        self.assertEqual(plan, [])
        self.assertIn("background timer: off here (FORNIXDB_TIMER=off)", sc.text())

    def test_the_full_wizard_skips_the_step_without_a_store_path(self):
        s = MemoryStore(db_path=":memory:")
        try:
            sc = _Script(*([""] * 12))
            wizard.run_configure(s, ask=sc.ask, out=sc.out)
            self.assertNotIn("Sync with your own", sc.text())
        finally:
            s.close()
