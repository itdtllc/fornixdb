"""Consolidated config view + health/doctor pass: a single place to see how a
store is set up, with suggested defaults (notably a disk cap, which is the one
recommended setting NOT applied out of the box)."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import json
import os
import tempfile
import unittest
from pathlib import Path

from fornixdb import doctor
from fornixdb.core import MemoryStore, FrozenStoreError
from fornixdb.multistore import get_config, set_config


class _FileStoreCase(unittest.TestCase):
    """doctor reports on a real, file-backed store (budget/footprint math needs
    a db file on disk — an in-memory store has no path)."""

    def setUp(self):
        self._db = tempfile.mktemp(suffix=".db")
        self.s = MemoryStore(db_path=self._db)

    def tearDown(self):
        self.s.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self._db + suffix)
            except OSError:
                pass


class TestConfigOverview(_FileStoreCase):
    def test_overview_covers_the_key_settings(self):
        keys = {k for k, _ in doctor.config_overview(self.s)}
        for expected in ("capture_mode", "ingest_mode", "vectors",
                         "disk_budget", "frozen", "MCP tools",
                         "proactive_recall", "session_capture"):
            self.assertIn(expected, keys)

    def test_reflects_a_changed_setting(self):
        set_config(self.s, "capture_mode", "explicit")
        rows = dict(doctor.config_overview(self.s))
        self.assertEqual(rows["capture_mode"], "explicit")

    def test_every_overview_item_has_a_default(self):
        # a read-only `config` run must be able to show a default for every
        # option, so none is left blank/unset for the user
        keys = {k for k, _ in doctor.config_overview(self.s)}
        self.assertTrue(keys <= set(doctor.CONFIG_DEFAULTS),
                        f"missing defaults for: {keys - set(doctor.CONFIG_DEFAULTS)}")

    def test_format_config_shows_defaults_when_provided(self):
        out = doctor.format_config(doctor.config_overview(self.s),
                                   doctor.CONFIG_DEFAULTS)
        self.assertIn("[default:", out)


class TestSuggestedDefaults(_FileStoreCase):
    def test_disk_budget_suggested_and_unsatisfied_by_default(self):
        rows = {r["key"]: r for r in doctor.suggested_settings(self.s)}
        self.assertIn("disk_budget_mb", rows)
        self.assertFalse(rows["disk_budget_mb"]["satisfied"])  # never-delete default
        self.assertGreaterEqual(int(rows["disk_budget_mb"]["suggested"]), 1)

    def test_code_defaults_report_satisfied(self):
        rows = {r["key"]: r for r in doctor.suggested_settings(self.s)}
        for k in ("budget_policy", "capture_mode", "vectors",
                  "session_capture"):
            self.assertTrue(rows[k]["satisfied"], f"{k} should be satisfied")
        # the push rungs are the owner's choice: suggesting a value would let
        # `configure` undo a `level` someone picked on purpose
        self.assertNotIn("proactive_recall", rows)

    def test_capture_mode_suggests_auto(self):
        rows = {r["key"]: r for r in doctor.suggested_settings(self.s)}
        self.assertEqual(rows["capture_mode"]["suggested"], "auto")
        # `auto` is also the out-of-box mode, so a fresh store is satisfied
        self.assertTrue(rows["capture_mode"]["satisfied"])
        set_config(self.s, "capture_mode", "suggest")
        rows = {r["key"]: r for r in doctor.suggested_settings(self.s)}
        self.assertFalse(rows["capture_mode"]["satisfied"])

    def test_suggested_budget_is_bounded_by_ceiling(self):
        from fornixdb.db import DEFAULT_MACHINE_CAP_MAX_MB
        self.assertLessEqual(doctor.suggested_disk_budget_mb(self.s),
                             DEFAULT_MACHINE_CAP_MAX_MB)

    def test_apply_suggested_sets_only_unsatisfied(self):
        applied = doctor.apply_suggested(self.s)
        self.assertTrue(any(a.startswith("disk_budget_mb") for a in applied))
        # capture_mode / budget_policy were already at the default → not re-applied
        self.assertFalse(any(a.startswith("capture_mode") for a in applied))
        self.assertFalse(any(a.startswith("budget_policy") for a in applied))
        # and now the cap is actually set
        self.assertIsNotNone(get_config(self.s, "disk_budget_mb"))
        # second run is a no-op (idempotent — nothing left unsatisfied here)
        self.assertEqual(doctor.apply_suggested(self.s), [])

    def test_apply_refused_on_frozen_store(self):
        set_config(self.s, "frozen", "1")
        self.s.__dict__.pop("_frozen_cache", None)
        with self.assertRaises(FrozenStoreError):
            doctor.apply_suggested(self.s)


class TestDiagnose(_FileStoreCase):
    def test_schema_row_ok(self):
        rows = doctor.diagnose(self.s, host_paths=())
        self.assertTrue(any(r["level"] == "ok" and "schema" in r["msg"]
                            for r in rows))

    def test_missing_hooks_warn_when_no_settings_file(self):
        with tempfile.TemporaryDirectory() as d:       # Claude Code's folder, no settings yet
            rows = doctor.diagnose(self.s, host_paths=[str(Path(d) / "settings.json")])
        warns = [r["msg"] for r in rows if r["level"] == "warn"]
        self.assertTrue(any("SessionEnd" in m for m in warns))
        self.assertTrue(any("UserPromptSubmit" in m for m in warns))

    def test_no_warning_about_claude_code_where_it_is_not_installed(self):
        with tempfile.TemporaryDirectory() as d:
            rows = doctor.diagnose(
                self.s, host_paths=[str(Path(d) / "none" / "settings.json")])
        self.assertFalse([r for r in rows if r["level"] == "warn" and "hook" in r["msg"]])
        self.assertTrue([r for r in rows if "INTEGRATION.md" in r["msg"]])

    def test_hooks_detected_when_module_in_settings(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "settings.json"
            f.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [
                {"command": "py -m fornixdb.adapters.claude_code_recall --db x"}]}]}}))
            hs = doctor.host_hook_status([str(f)])
        wired = {r["hook"]: r["wired"] for r in hs["hooks"]}
        self.assertTrue(wired["UserPromptSubmit recall"])
        self.assertFalse(wired["SessionEnd capture"])  # not in this file

    def test_no_budget_emits_info(self):
        rows = doctor.diagnose(self.s, host_paths=())
        self.assertTrue(any(r["level"] == "info" and "budget" in r["msg"]
                            for r in rows))


if __name__ == "__main__":
    unittest.main()


class TestChangedDefaults(_FileStoreCase):
    """An upgrade that changes a default the owner never set must not be silent."""

    def _row(self, recorded, *, store=None, gist="an old fact"):
        st = store or self.s
        mid = st.store(gist=gist)
        st.conn.execute("UPDATE memory SET recorded_time = ? WHERE id = ?",
                        (recorded, mid))
        st.conn.commit()
        return mid

    def _msgs(self):
        return [r["msg"] for r in doctor.diagnose(self.s, host_paths=())
                if "default changed in" in r["msg"]]

    def test_an_old_store_hears_about_both_changes_and_how_to_undo_them(self):
        self._row("2026-06-28T10:00:00")
        push, capture = self._msgs()
        self.assertIn("1.7.0", push)
        self.assertIn("`fornixdb level L4`", push)
        self.assertIn("1.9.0", capture)
        self.assertIn("`fornixdb config capture_mode suggest`", capture)

    def test_a_new_or_empty_store_hears_nothing(self):
        self.assertEqual(self._msgs(), [])
        self._row("2026-12-11T10:00:00")
        self.assertEqual(self._msgs(), [])

    def test_a_store_made_between_the_changes_hears_only_the_later_one(self):
        self._row("2026-09-30T10:00:00")
        self.assertEqual(len(self._msgs()), 1)
        self.assertIn("1.9.0", self._msgs()[0])

    def test_every_command_it_names_works_and_ends_the_notice(self):
        from fornixdb.cli import main
        import contextlib, io
        self._row("2026-06-28T10:00:00")
        for i, (_, _, keys, _, old, keep) in enumerate(doctor._CHANGED_DEFAULTS):
            for cmd in (old, keep):
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = main(["--db", self._db, *cmd.split()[1:]])
                self.assertIn(rc, (0, None), cmd)
                left = doctor.changed_defaults(self.s)
                self.assertFalse(any(cmd in r["msg"] for r in left), cmd)
                for k in (*keys, "capture_mode"):
                    self.s.conn.execute("DELETE FROM meta WHERE key = ?", (k,))
                self.s.conn.commit()

    def test_old_rows_that_arrived_by_merge_do_not_age_a_new_store(self):
        from fornixdb.merge import merge_stores
        src_path = tempfile.mktemp(suffix=".db")
        src = MemoryStore(db_path=src_path)
        try:
            self._row("2026-06-28T10:00:00", store=src)
            merge_stores(src_path, self.s.conn)
            self.assertEqual(self.s.conn.execute(
                "SELECT COUNT(*) FROM memory").fetchone()[0], 1)
            self.assertEqual(self._msgs(), [])
        finally:
            src.close()
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(src_path + suffix):
                    os.remove(src_path + suffix)

    def test_an_old_store_still_hears_it_after_its_rows_came_back_by_sync(self):
        mid = self._row("2026-06-28T10:00:00")
        self.s.conn.execute("INSERT INTO merge_origin(source_store, source_row, "
                            "memory_id) VALUES ('server', 1, ?)", (mid,))
        self.s.conn.commit()
        self.assertEqual(len(self._msgs()), 2)


class TestConfigIntegrityScannerGaps(_FileStoreCase):
    def test_every_setting_sync_keeps_is_known(self):
        import re
        src = (Path(doctor.__file__).parent / "sync.py").read_text(encoding="utf-8")
        kept = set(re.findall(r"\b(sync_[a-z_]+)=", src))
        self.assertIn("sync_unlinks", kept)
        self.assertEqual(kept - doctor._INDIRECT_CONFIG_READERS, set())

    """Keys that ARE read, but not by a literal get_config("name") call — the
    scanner has to be told about each one or it reports a healthy store as sick.
    Every warning on the live store was one of these: 37 of them, all false.
    """

    def _flagged(self):
        import re
        return {m.group(1) for m in
                (re.search(r"config '([^']+)'", r["msg"])
                 for r in doctor.config_integrity(self.s)) if m}

    def test_per_session_writeback_key_is_not_flagged(self):
        # built by proactive._writeback_key(session_id), so the literal scan
        # cannot see it — and one lands per session, forever
        set_config(self.s, "writeback_hint_shown_abc-123", "1")
        self.assertNotIn("writeback_hint_shown_abc-123", self._flagged())

    def test_keys_read_through_a_named_constant_are_not_flagged(self):
        # mcp_server._TOOLS_ENABLED_KEY and reproject.UNDO_KEY
        set_config(self.s, "mcp_tools_enabled", "see_image")
        set_config(self.s, "reproject_undo", "[]")
        flagged = self._flagged()
        self.assertNotIn("mcp_tools_enabled", flagged)
        self.assertNotIn("reproject_undo", flagged)

    def test_store_identity_and_sync_state_are_not_flagged(self):
        # written and read with raw SQL by merge.py / sync.py
        keys = ("store_uuid", "sync_down_seq", "sync_last", "sync_last_try",
                "sync_last_error", "sync_server_uuid")
        for k in keys:
            set_config(self.s, k, "x")
        flagged = self._flagged()
        for k in keys:
            self.assertNotIn(k, flagged)

    def test_a_genuinely_unread_key_is_still_flagged(self):
        # the check must still do its job — this is the bug class it exists for
        set_config(self.s, "prooactive_recall", "on")     # typo, nothing reads it
        self.assertIn("prooactive_recall", self._flagged())

    def test_every_session_scoped_prefix_is_recognized(self):
        from fornixdb.db import SESSION_SCOPED_META_PREFIXES
        for prefix in SESSION_SCOPED_META_PREFIXES:
            set_config(self.s, f"{prefix}some-session-id", "x")
        flagged = self._flagged()
        for prefix in SESSION_SCOPED_META_PREFIXES:
            self.assertNotIn(f"{prefix}some-session-id", flagged, prefix)
