#!/usr/bin/env python3
"""Unit tests for ambient-browser MCP v1.3.9 (Ronde 2 R2-13 — exit-path
P0 fix: the v1.3.5 rule "close any unattributed post-snapshot
background tab" killed Dre's tabs at exit, proven live 2026-12-03).

Covers, with a stubbed CDP layer (no Chrome, no network):
  (a) unattributed background CONTENT tab, pre-session, clicked True
      or False -> NEVER closed (the discriminator case);
  (b) own tab -> closes;
  (c) dead-owner orphan -> closes;
  (d) visible tab -> never closes;
  (e) tab in tabs_before (Dre's) -> never closes;
  (f) orphan blank post-snapshot -> closes;
  (g) _skip_reason mirror: owner None + non-blank -> "unattributed";
      owner None + blank -> None (still a close candidate);
  (h) _snapshot_tabs re-take: after browser_done (snapshot_taken True,
      navigated False) the snapshot is taken again with the fresh tab
      list; mid-use (navigated True) the baseline stays frozen.

Run: python3 tests/test_mcp_exit_139.py
"""
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

FIXES = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "mcp139", str(FIXES / "ambient-browser-mcp.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

DEAD_PID = "999991"  # never a live pid in the test run
LIVE_PID = str(os.getpid())


class TestExitCandidates139(unittest.TestCase):
    def test_a_unattributed_content_never_closes(self):
        # Discriminator: a content tab with no owner record — e.g. a
        # tab Dre opened after the server's snapshot — must survive
        # the exit path whatever this process did.
        for clicked in (False, True):
            out = m._cleanup_candidates(
                live_ids={"t-dre-bg"}, before_ids=set(), own_tab=None,
                seen={}, tabs_by_pid={}, my_pid=LIVE_PID,
                clicked=clicked, visible_ids=set())
            self.assertNotIn("t-dre-bg", out)

    def test_b_own_tab_closes(self):
        out = m._cleanup_candidates(
            live_ids={"t-own", "t-base"}, before_ids={"t-base"},
            own_tab="t-own", seen={}, tabs_by_pid={}, my_pid=LIVE_PID,
            clicked=False, visible_ids=set())
        self.assertIn("t-own", out)
        self.assertNotIn("t-base", out)

    def test_c_dead_owner_orphan_closes(self):
        out = m._cleanup_candidates(
            live_ids={"t-orph"}, before_ids=set(), own_tab=None,
            seen={"t-orph": DEAD_PID}, tabs_by_pid={}, my_pid=LIVE_PID,
            clicked=False, visible_ids=set())
        self.assertIn("t-orph", out)

    def test_d_visible_tab_never_closes(self):
        out = m._cleanup_candidates(
            live_ids={"t-vis"}, before_ids=set(), own_tab=None,
            seen={}, tabs_by_pid={}, my_pid=LIVE_PID,
            clicked=True, visible_ids={"t-vis"})
        self.assertNotIn("t-vis", out)

    def test_e_tabs_before_never_close(self):
        out = m._cleanup_candidates(
            live_ids={"t-dre"}, before_ids={"t-dre"}, own_tab=None,
            seen={}, tabs_by_pid={}, my_pid=LIVE_PID,
            clicked=True, visible_ids=set())
        self.assertNotIn("t-dre", out)

    def test_f_orphan_blank_closes(self):
        out = m._cleanup_candidates(
            live_ids={"t-blank"}, before_ids=set(), own_tab=None,
            seen={}, tabs_by_pid={}, my_pid=LIVE_PID,
            clicked=False, blank_ids={"t-blank"}, visible_ids=set())
        self.assertIn("t-blank", out)


class TestSkipReasonMirror139(unittest.TestCase):
    def test_g_unattributed_content_skipped(self):
        self.assertEqual(m._skip_reason(
            "t", "https://example.com", set(), [], set(), set(),
            None, LIVE_PID, False, set()), "unattributed")
        # Clicked does not change it: owner None + content is never
        # a candidate under v1.3.9, with or without a click.
        self.assertEqual(m._skip_reason(
            "t", "https://example.com", set(), [], set(), set(),
            None, LIVE_PID, True, set()), "unattributed")

    def test_g_unattributed_blank_still_candidate(self):
        self.assertIsNone(m._skip_reason(
            "t", "about:blank", set(), [], set(), set(),
            None, LIVE_PID, False, {"t"}))


class TestSnapshotRetake139(unittest.TestCase):
    def setUp(self):
        self._saved_proc = dict(m._PROC)

    def tearDown(self):
        m._PROC.clear()
        m._PROC.update(self._saved_proc)

    def _pages(self, ids):
        return [{"id": tid, "url": "https://example.com/" + tid,
                 "title": tid} for tid in ids]

    def test_h_retake_after_browser_done(self):
        # State browser_done leaves behind: snapshot taken, but this
        # use has not navigated. A new tab list must become the new
        # baseline (the tab Dre opened between sessions is protected).
        m._PROC["snapshot_taken"] = True
        m._PROC["navigated"] = False
        m._PROC["own_tab"] = None
        m._PROC["tabs_before"] = ["t-old"]
        saved = {}

        def fake_save(rec):
            saved.update(rec)

        with mock.patch.object(m, "_list_pages",
                               return_value=self._pages(
                                   ["t-old", "t-dre-new"])), \
             mock.patch.object(m, "_load_state",
                               return_value={"created": []}), \
             mock.patch.object(m, "_save_hygiene",
                               side_effect=fake_save), \
             mock.patch.object(m, "_sweep_orphans", return_value=[]), \
             mock.patch.object(m, "_state_lock"), \
             mock.patch.object(m, "_log"):
            m._snapshot_tabs()
        self.assertEqual(m._PROC["tabs_before"], ["t-old", "t-dre-new"])
        self.assertEqual([t["id"] for t in saved.get("tabs_before", [])],
                         ["t-old", "t-dre-new"])

    def test_h_frozen_mid_use(self):
        # Mid-use (navigated True) the baseline must stay frozen, so
        # tabs created during this use can still close at exit.
        m._PROC["snapshot_taken"] = True
        m._PROC["navigated"] = True
        m._PROC["own_tab"] = "t-own"
        m._PROC["tabs_before"] = ["t-old"]
        old_rec = {"tabs_before": [{"id": "t-old"}]}
        saved_calls = []

        with mock.patch.object(m, "_list_pages",
                               return_value=self._pages(
                                   ["t-old", "t-own", "t-leak"])), \
             mock.patch.object(m, "_load_hygiene",
                               return_value=old_rec), \
             mock.patch.object(m, "_save_hygiene",
                               side_effect=lambda r: saved_calls.append(r)), \
             mock.patch.object(m, "_log"):
            rec = m._snapshot_tabs()
        self.assertEqual(rec, old_rec)
        self.assertEqual(m._PROC["tabs_before"], ["t-old"])
        self.assertEqual(saved_calls, [])


if __name__ == "__main__":
    unittest.main()
