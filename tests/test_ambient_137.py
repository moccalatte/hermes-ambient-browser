#!/usr/bin/env python3
"""Unit tests for ambient-browser MCP v1.3.7 (D44-tab-close, B1c fixes
for battery findings F1 / F2 / F5).

Covers, with a stubbed CDP layer (no Chrome, no network):
  F1  _tidy_tabs (battery C7 shape): a baseline chrome://newtab/ with
      owner None is NEVER closed by tidy — not as a dead-owner orphan
      (it has no owner) and not as a spare blank (the just-created own
      tab must not make it the "second blank"); a non-baseline blank
      IS still reaped as a spare when 2+ closable blanks exist, and a
      dead-owner tab IS still reaped — and the log line names the real
      trigger ("spare-blank" vs "dead-owner", never the wrong one).
      Also: the hygiene-file fallback protects the baseline when this
      process has not snapshotted yet (tidy runs before snapshot in
      browser_open).
  F2  _restore_on_exit retry (battery C7 shape): after done #1 reset
      own_tab/navigated (last-tab spare), done #2/#3 still report the
      spared tab from a FRESH /json/list — remaining_count=1, never
      the false 0 — and no close is attempted on a retry (idempotent
      about closing, honest about the census). Also via
      tool_browser_done with tidy + lock release stubbed.
  F5  _managed_tab abandonment (battery C7: own tab 5428B342 gone with
      one log line total): when the own tab is missing from /json/list
      the abandonment is LOGGED before a replacement is created
      (both the _PROC branch and the STATE branch); and the
      settle-retry close in _restore_on_exit logs attempt + outcome
      (it was the one /json/close in the file with no log line).

Run: python3 tests/test_ambient_137.py
"""
import importlib.util
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

FIXES = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "mcp137", str(FIXES / "ambient-browser-mcp.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

DEAD_PID = "999991"  # never a live pid in the test run
MY_PID = str(os.getpid())

BASE_PAGE = {"id": "t-base", "url": "chrome://newtab/", "title": "New Tab"}
OWN_PAGE = {"id": "t-own", "url": "https://example.com", "title": "Example"}


class ProcGuard(unittest.TestCase):
    def setUp(self):
        self._saved_proc = dict(m._PROC)

    def tearDown(self):
        m._PROC.clear()
        m._PROC.update(self._saved_proc)


def _tidy(pages, proc, state, hygiene=None, close_map=None):
    """Run _tidy_tabs stubbed; return (closed_count, closed_tids, logs)."""
    closed = []

    def fake_close(tid):
        closed.append(tid)
        return (close_map or {}).get(tid, True)

    logs = []
    with mock.patch.object(m, "_list_pages", return_value=list(pages)), \
         mock.patch.object(m, "_load_state", return_value=state), \
         mock.patch.object(m, "_save_state"), \
         mock.patch.object(m, "_state_lock"), \
         mock.patch.object(m, "_keep_patterns", return_value=[]), \
         mock.patch.object(m, "_close_target", side_effect=fake_close), \
         mock.patch.object(m, "_target_openers", return_value=None), \
         mock.patch.object(m, "_load_hygiene",
                           return_value=(hygiene or {})), \
         mock.patch.object(m, "_log", side_effect=logs.append):
        m._PROC.update(proc)
        n = m._tidy_tabs()
    return n, closed, logs


class TestTidyBaseline137(ProcGuard):
    def test_c7_shape_baseline_newtab_survives(self):
        # C7, faithfully: [baseline newtab (owner None), own tab that
        # is ITSELF still a fresh blank (created 08:50:31, not yet
        # navigated when tidy ran 08:50:36)]. The old code counted two
        # blanks and reaped the baseline first (list order); the fix
        # must close nothing at all.
        own_blank = {"id": "t-own", "url": "chrome://newtab/",
                     "title": "New Tab"}
        state = {"tabs": {}, "seen": {}, "created": [], "managed": None}
        proc = {"own_tab": "t-own", "snapshot_taken": True,
                "tabs_before": ["t-base"], "clicked": False}
        n, closed, logs = _tidy(
            [BASE_PAGE, own_blank], proc, state)
        self.assertEqual(n, 0)
        self.assertEqual(closed, [])
        self.assertFalse(any("t-base" in l and "tidy closed" in l
                             for l in logs), f"baseline closed: {logs}")

    def test_hygiene_fallback_protects_before_snapshot(self):
        # Tidy runs before _snapshot_tabs in browser_open, so _PROC
        # tabs_before is empty — the previous process's hygiene record
        # is the baseline source. Same C7 shape, same survival.
        own_blank = {"id": "t-own", "url": "chrome://newtab/",
                     "title": "New Tab"}
        state = {"tabs": {}, "seen": {}, "created": [], "managed": None}
        proc = {"own_tab": "t-own", "snapshot_taken": False,
                "tabs_before": [], "clicked": False}
        hygiene = {"tabs_before": [{"id": "t-base",
                                    "url": "chrome://newtab/"}]}
        n, closed, logs = _tidy(
            [BASE_PAGE, own_blank], proc, state, hygiene=hygiene)
        self.assertEqual(n, 0)
        self.assertEqual(closed, [])

    def test_non_baseline_spare_blanks_still_reaped_with_real_label(self):
        # Blanks beyond the one kept spare are still reaped — the
        # baseline newtab IS the kept spare, so both extra blanks go,
        # the baseline is untouched, and the log says "spare-blank" —
        # not "dead-owner".
        b2 = {"id": "t-b2", "url": "about:blank", "title": ""}
        b3 = {"id": "t-b3", "url": "about:blank", "title": ""}
        state = {"tabs": {}, "seen": {}, "created": [], "managed": None}
        proc = {"own_tab": "t-own", "snapshot_taken": True,
                "tabs_before": ["t-base"], "clicked": False}
        n, closed, logs = _tidy(
            [BASE_PAGE, OWN_PAGE, b2, b3], proc, state)
        self.assertEqual(n, 2)
        self.assertEqual(closed, ["t-b2", "t-b3"])
        self.assertTrue(any("tidy closed spare-blank tab" in l for l in logs),
                        f"no spare-blank line in: {logs}")
        self.assertFalse(any("t-base" in l and "tidy closed" in l
                             for l in logs))

    def test_dead_owner_still_reaped_with_real_label(self):
        dead = {"id": "t-dead", "url": "https://example.com/dead",
                "title": "Dead"}
        state = {"tabs": {}, "seen": {"t-dead": DEAD_PID},
                 "created": [], "managed": None}
        proc = {"own_tab": "t-own", "snapshot_taken": True,
                "tabs_before": ["t-base"], "clicked": False}
        n, closed, logs = _tidy(
            [BASE_PAGE, OWN_PAGE, dead], proc, state)
        self.assertEqual(closed, ["t-dead"])
        self.assertTrue(any("tidy closed dead-owner tab" in l for l in logs),
                        f"no dead-owner line in: {logs}")


class TestRestoreRetryHonest137(ProcGuard):
    def _run_retry(self, pages):
        """_PROC already in post-done state (own None, not navigated)."""
        closes = []
        logs = []
        with mock.patch.object(m, "_list_pages", return_value=list(pages)), \
             mock.patch.object(m, "_close_target",
                               side_effect=lambda tid: closes.append(tid) or True), \
             mock.patch.object(m, "_log", side_effect=logs.append):
            m._PROC["own_tab"] = None
            m._PROC["navigated"] = False
            outs = [m._restore_on_exit() for _ in range(3)]
        return outs, closes, logs

    def test_repeat_done_reports_spared_tab(self):
        # C7 done #1 spared the last tab; done #2/#3 must report it.
        spared = {"id": "t-spared",
                  "url": "https://www.threads.com/search?q=kopi%20tubruk",
                  "title": "Search"}
        outs, closes, logs = self._run_retry([spared])
        self.assertEqual(len(outs), 3)
        for out in outs:
            self.assertEqual(out["remaining_count"], 1)
            self.assertEqual(out["remaining"], [spared["url"]])
            self.assertEqual(out["closed"], [])
            self.assertEqual(out["closed_verified"], [])
            self.assertEqual(out["still_open"], [])
            self.assertEqual(out["skipped"], "already done")
        self.assertEqual(closes, [], "retry must not close anything")

    def test_repeat_done_after_full_close_reports_zero_truthfully(self):
        # The honest 0: when CDP really lists nothing, 0 is correct.
        outs, closes, _ = self._run_retry([])
        for out in outs:
            self.assertEqual(out["remaining_count"], 0)
            self.assertEqual(out["remaining"], [])
        self.assertEqual(closes, [])

    def test_tool_browser_done_retry(self):
        spared = {"id": "t-spared",
                  "url": "https://www.threads.com/search?q=kopi%20tubruk",
                  "title": "Search"}
        with mock.patch.object(m, "_tidy_tabs", return_value=0), \
             mock.patch.object(m, "_d44_release_lock"), \
             mock.patch.object(m, "_list_pages", return_value=[spared]), \
             mock.patch.object(m, "_log"):
            m._PROC["own_tab"] = None
            m._PROC["navigated"] = False
            r2 = m.tool_browser_done({})
            r3 = m.tool_browser_done({})
        for r in (r2, r3):
            self.assertTrue(r["ok"])
            self.assertEqual(r["remaining_count"], 1)
            self.assertEqual(r["remaining"], [spared["url"]])


class TestManagedTabAbandonment137(ProcGuard):
    def test_own_tab_gone_is_logged_before_replacement(self):
        # C7 F5: _PROC own tab missing from /json/list -> log the
        # abandonment, then create the replacement (and log that too).
        pages = [BASE_PAGE]  # t-old genuinely gone, no list failure
        new_tab = {"id": "t-new", "url": "about:blank",
                   "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/t-new"}
        state = {"tabs": {MY_PID: "t-old"}, "created": ["t-old"],
                 "managed": None}
        saved = {}
        logs = []
        with mock.patch.object(m, "_list_pages", return_value=list(pages)), \
             mock.patch.object(m, "_new_tab", return_value=dict(new_tab)), \
             mock.patch.object(m, "_load_state", return_value=state), \
             mock.patch.object(m, "_save_state",
                               side_effect=lambda s: saved.update(s)), \
             mock.patch.object(m, "_state_lock"), \
             mock.patch.object(m, "_log", side_effect=logs.append):
            m._PROC["own_tab"] = "t-old"
            got = m._managed_tab()
        self.assertEqual(got["id"], "t-new")
        self.assertEqual(m._PROC["own_tab"], "t-new")
        self.assertTrue(any("t-old" in l and "gone from /json/list" in l
                            for l in logs),
                        f"no abandonment line in: {logs}")
        self.assertTrue(any("t-new" in l and "created for pid" in l
                            for l in logs))

    def test_state_branch_abandonment_logged_once(self):
        # _PROC has no own tab (post-done reset) but STATE still
        # records one that is gone from /json/list.
        pages = [BASE_PAGE]
        new_tab = {"id": "t-new", "url": "about:blank",
                   "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/t-new"}
        state = {"tabs": {MY_PID: "t-old"}, "created": ["t-old"],
                 "managed": None}
        logs = []
        with mock.patch.object(m, "_list_pages", return_value=list(pages)), \
             mock.patch.object(m, "_new_tab", return_value=dict(new_tab)), \
             mock.patch.object(m, "_load_state", return_value=state), \
             mock.patch.object(m, "_save_state"), \
             mock.patch.object(m, "_state_lock"), \
             mock.patch.object(m, "_log", side_effect=logs.append):
            m._PROC["own_tab"] = None
            got = m._managed_tab()
        self.assertEqual(got["id"], "t-new")
        abandon = [l for l in logs if "gone from /json/list" in l]
        self.assertEqual(len(abandon), 1, f"abandon lines: {logs}")
        self.assertIn("t-old", abandon[0])


class TestSettleRetryLogged137(ProcGuard):
    def test_retry_close_is_logged(self):
        # The settle retry must log attempt + outcome: it was the one
        # /json/close in the file with no log line (F5 audit gap).
        pages_before = [
            BASE_PAGE,
            {"id": "t-own", "url": "https://example.com", "title": "Example"},
            {"id": "t-leak", "url": "https://example.org", "title": "Leak"},
        ]
        after_pages = [BASE_PAGE]
        calls = []
        closes = []

        def fake_list():
            calls.append(1)
            # 1st: pre-close; 2nd (settle check): t-own's close took
            # effect but t-leak is STILL listed, so the retry fires
            # for t-leak only; 3rd (final): tab gone.
            if len(calls) == 1:
                return list(pages_before)
            if len(calls) == 2:
                return [BASE_PAGE,
                        {"id": "t-leak", "url": "https://example.org",
                         "title": "Leak"}]
            return list(after_pages)

        logs = []
        state = {"tabs": {}, "seen": {"t-leak": MY_PID},
                 "created": ["t-own", "t-leak"], "managed": None}
        with mock.patch.object(m, "_list_pages", side_effect=fake_list), \
             mock.patch.object(m, "_load_state", return_value=state), \
             mock.patch.object(m, "_save_state"), \
             mock.patch.object(m, "_state_lock"), \
             mock.patch.object(m, "_keep_patterns", return_value=[]), \
             mock.patch.object(m, "_visible_tab_ids", return_value=set()), \
             mock.patch.object(m, "_close_target",
                               side_effect=lambda tid: closes.append(tid) or True), \
             mock.patch.object(m, "_target_openers", return_value=None), \
             mock.patch.object(m, "_load_hygiene",
                               return_value={"tabs_before": [{"id": "t-base"}]}), \
             mock.patch.object(m, "_save_hygiene"), \
             mock.patch.object(m, "_log", side_effect=logs.append), \
             mock.patch.object(m.time, "sleep"):
            m._PROC["own_tab"] = "t-own"
            m._PROC["navigated"] = True
            m._PROC["clicked"] = True
            m._PROC["snapshot_taken"] = True
            m._PROC["tabs_before"] = ["t-base"]
            out = m._restore_on_exit()
        # t-leak closed twice (initial + settle retry), t-own once.
        self.assertEqual(sorted(closes), ["t-leak", "t-leak", "t-own"])
        self.assertTrue(any("exit close retry" in l
                            and "https://example.org" in l for l in logs),
                        f"no retry line in: {logs}")
        # _reconcile_closed returns in sorted-tid order (t-leak first).
        self.assertEqual(out["closed_verified"],
                         ["https://example.org", "https://example.com"])
        self.assertEqual(out["still_open"], [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
