#!/usr/bin/env python3
"""Unit tests for ambient-browser MCP v1.3.5 (tab hygiene — close
before/after, Dre 2026-12-03: agents MUST close tabs before and after
using the browser; the v1.3.3 mechanism never closed them in practice).
v1.3.9 (R2-13, 2026-12-04): H1 rule reversed — see below.

Covers, with a stubbed CDP layer (no Chrome, no network):
  H1  _cleanup_candidates: unattributed post-snapshot CONTENT tab
      NEVER closes (v1.3.9 — the v1.3.5 rule that closed it killed
      Dre's tabs, R2-5 P0); an unattributed post-snapshot BLANK still
      closes; the currently-visible tab never closes; tabs_before
      (Dre's) never close; tabs owned by a LIVE other process never
      close; dead-owner orphans close; own tab closes.
  H2  _orphan_candidates: registry tab with dead owner closes; with
      unknown owner (None) closes; with live owner does not; own pid
      does not; visible tab does not.
  H3  _visible_tab_ids: 'visible' document -> in set; 'hidden' -> not;
      missing websocket URL -> treated visible (safe); eval raising ->
      treated visible (safe).
  H4  _tidy_tabs prune (regression): records for LIVE tabs survive even
      when the owner pid is dead (the old code dropped them, making the
      tab unattributed and immortal).

Run: python3 tests/test_ambient_135.py
"""
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

FIXES = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "mcp135", str(FIXES / "ambient-browser-mcp.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

DEAD_PID = "999991"  # never a live pid in the test run
LIVE_PID = str(os.getpid())


class TestCleanupCandidates135(unittest.TestCase):
    def test_unattributed_post_snapshot_content_never_closes(self):
        # v1.3.9 (R2-13): the v1.3.5 rule closed ANY unattributed
        # post-snapshot background tab — and killed Dre's tabs at exit
        # (R2-5 P0). A content tab with no owner record NEVER closes
        # on this path anymore, clicked or not.
        for clicked in (False, True):
            out = m._cleanup_candidates(
                live_ids={"t-agent", "t-keep"},
                before_ids=set(), own_tab=None, seen={}, tabs_by_pid={},
                my_pid=DEAD_PID, clicked=clicked, visible_ids=set())
            self.assertNotIn("t-agent", out)

    def test_unattributed_post_snapshot_blank_still_closes(self):
        # v1.3.9: the blank/newtab exception survives — about:blank
        # only comes from the agent path, so an unattributed blank is
        # still agent chrome and still closes.
        out = m._cleanup_candidates(
            live_ids={"t-blank"},
            before_ids=set(), own_tab=None, seen={}, tabs_by_pid={},
            my_pid=DEAD_PID, clicked=False, blank_ids={"t-blank"},
            visible_ids=set())
        self.assertIn("t-blank", out)

    def test_visible_tab_never_closes(self):
        out = m._cleanup_candidates(
            live_ids={"t-vis"}, before_ids=set(), own_tab=None,
            seen={}, tabs_by_pid={}, my_pid=DEAD_PID, clicked=True,
            visible_ids={"t-vis"})
        self.assertNotIn("t-vis", out)

    def test_before_ids_never_close(self):
        out = m._cleanup_candidates(
            live_ids={"t-dre"}, before_ids={"t-dre"}, own_tab=None,
            seen={}, tabs_by_pid={}, my_pid=DEAD_PID, clicked=True,
            visible_ids=set())
        self.assertNotIn("t-dre", out)

    def test_live_other_process_never_closes(self):
        out = m._cleanup_candidates(
            live_ids={"t-other"}, before_ids=set(), own_tab=None,
            seen={}, tabs_by_pid={LIVE_PID: "t-other"},
            my_pid=DEAD_PID, clicked=True, visible_ids=set())
        self.assertNotIn("t-other", out)

    def test_dead_owner_orphan_closes(self):
        out = m._cleanup_candidates(
            live_ids={"t-orph"}, before_ids=set(), own_tab=None,
            seen={"t-orph": DEAD_PID}, tabs_by_pid={},
            my_pid=LIVE_PID, clicked=False, visible_ids=set())
        self.assertIn("t-orph", out)

    def test_own_tab_closes_even_in_before(self):
        out = m._cleanup_candidates(
            live_ids={"t-own"}, before_ids={"t-own"}, own_tab="t-own",
            seen={}, tabs_by_pid={}, my_pid=DEAD_PID, clicked=False,
            visible_ids=set())
        self.assertIn("t-own", out)


class TestOrphanCandidates135(unittest.TestCase):
    def test_dead_owner_closes(self):
        out = m._orphan_candidates(
            {"t1"}, {"t1": DEAD_PID}, my_pid=LIVE_PID)
        self.assertIn("t1", out)

    def test_unknown_owner_closes(self):
        out = m._orphan_candidates(
            {"t1"}, {"t1": None}, my_pid=LIVE_PID)
        self.assertIn("t1", out)

    def test_live_owner_spared(self):
        out = m._orphan_candidates(
            {"t1"}, {"t1": LIVE_PID}, my_pid=DEAD_PID)
        self.assertNotIn("t1", out)

    def test_own_pid_spared(self):
        out = m._orphan_candidates(
            {"t1"}, {"t1": LIVE_PID}, my_pid=LIVE_PID)
        self.assertNotIn("t1", out)

    def test_visible_spared(self):
        out = m._orphan_candidates(
            {"t1"}, {"t1": DEAD_PID}, my_pid=LIVE_PID,
            visible_ids={"t1"})
        self.assertNotIn("t1", out)

    def test_not_live_ignored(self):
        out = m._orphan_candidates(
            set(), {"t1": DEAD_PID}, my_pid=LIVE_PID)
        self.assertEqual(out, set())


class TestVisibleTabIds135(unittest.TestCase):
    def _pages(self):
        return [
            {"id": "a", "webSocketDebuggerUrl": "ws://x/a"},
            {"id": "b", "webSocketDebuggerUrl": "ws://x/b"},
            {"id": "c"},  # no websocket -> visible (safe)
            {"id": "d", "webSocketDebuggerUrl": "ws://x/d"},
        ]

    def test_visibility_states(self):
        def fake_eval(ws, expr, timeout=3.0):
            return {"ws://x/a": "visible", "ws://x/b": "hidden"}.get(ws)
        with mock.patch.object(m, "_cdp_eval", side_effect=fake_eval):
            self.assertEqual(m._visible_tab_ids(self._pages()), {"a", "c"})

    def test_eval_failure_is_visible(self):
        def boom(ws, expr, timeout=3.0):
            raise RuntimeError("no CDP")
        with mock.patch.object(m, "_cdp_eval", side_effect=boom):
            self.assertEqual(
                m._visible_tab_ids(self._pages()), {"a", "b", "c", "d"})


class TestTidyPrune135(unittest.TestCase):
    def test_live_tab_record_survives_dead_owner(self):
        # Regression (v1.3.5): the old prune dropped tabs_map entries of
        # dead pids even when the tab was still LIVE — so a tab spared
        # by the last-tab guard lost its owner record and became
        # unattributed and immortal. With one live tab the tidy loop
        # spares it (last page tab); the record MUST survive.
        saved = {}

        def fake_list_pages():
            return [{"id": "t-live", "url": "https://example.com",
                     "title": "ex"}]

        state = {"tabs": {DEAD_PID: "t-live"}, "seen": {},
                 "created": [], "managed": None}
        with mock.patch.object(m, "_list_pages", side_effect=fake_list_pages), \
             mock.patch.object(m, "_load_state", return_value=state), \
             mock.patch.object(m, "_save_state",
                               side_effect=lambda s: saved.update(s)), \
             mock.patch.object(m, "_state_lock"), \
             mock.patch.object(m, "_keep_patterns", return_value=[]), \
             mock.patch.object(m, "_close_target", return_value=True), \
             mock.patch.object(m, "_target_openers", return_value=None):
            m._PROC["own_tab"] = None
            m._PROC["snapshot_taken"] = False
            m._PROC["clicked"] = False
            closed = m._tidy_tabs()
        self.assertEqual(closed, 0)  # last-tab guard spared it
        self.assertEqual(saved.get("tabs", {}), {DEAD_PID: "t-live"})


if __name__ == "__main__":
    unittest.main()
