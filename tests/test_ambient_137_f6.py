#!/usr/bin/env python3
"""Unit tests for ambient-browser MCP v1.3.7 (D44-tab-close, B1c2
follow-up F6 — close ORDER in _restore_on_exit).

Covers, with a stubbed CDP layer (no Chrome, no network):
  F6  _restore_on_exit (live turn 09:17:22Z, gateway v1.3.6): the
      frozen snapshot listed only the old baseline (CCC41E0D, long
      dead); a spare chrome://newtab/ (8AB1B89F) created AFTER the
      snapshot by a teardown was not baseline for that server, so it
      was a close candidate — and the old plain by-tid close order
      closed the spare FIRST (8... < 9...), leaving the agent's
      content tab (937C566E, threads search) as the last page tab,
      which the guard then spared. The fix orders candidates
      CONTENT-first, blank/newtab LAST, so the guard spares a blank
      instead: the agent tab closes, the census ends on 1 blank.
      Only the ORDER changed — the close set, the last-tab guard,
      and the P1 leak semantics (a blank still closes while >1 page
      tab remains) are unchanged.
  P1  A background leak (content AND blank) still closes at exit —
      the reorder must not let a blank leak survive while >1 tab
      remains, and blanks-only candidates still close down to the
      baseline.

Run: python3 tests/test_ambient_137_f6.py
Sensitivity: tests 1-3 MUST fail against the B1c v1.3.7 file (no F6)
— the old by-tid order closes the spare first and spares the agent
tab (tests 1-2), and closes the blank leak before the content leak
(test 3, which pins the content-first order); test 4 passes on both
(it pins pre-existing blanks-only behaviour).
"""
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

FIXES = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "mcp137f6", str(FIXES / "ambient-browser-mcp.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

MY_PID = str(os.getpid())

BASE_PAGE = {"id": "t-base", "url": "chrome://newtab/", "title": "New Tab"}
# F6, faithfully, with the live tids: the spare's tid sorts BEFORE the
# agent tab's tid, which is exactly why the old order closed it first.
SPARE_PAGE = {"id": "8AB1B89F", "url": "chrome://newtab/",
              "title": "New Tab"}
AGENT_PAGE = {"id": "937C566E",
              "url": "https://www.threads.com/search?q=kopi%20tubruk",
              "title": "Search"}
THREADS_URL = AGENT_PAGE["url"]


class ProcGuard(unittest.TestCase):
    def setUp(self):
        self._saved_proc = dict(m._PROC)

    def tearDown(self):
        m._PROC.clear()
        m._PROC.update(self._saved_proc)


def _restore(pages_seq, proc, state):
    """Run _restore_on_exit stubbed; return (out, closes, logs).

    pages_seq: the /json/list answers in call order — pre-close,
    settle check (only when something closed), final census.
    """
    closes = []
    logs = []
    with mock.patch.object(m, "_list_pages",
                           side_effect=[list(p) for p in pages_seq]), \
         mock.patch.object(m, "_load_state", return_value=state), \
         mock.patch.object(m, "_save_state"), \
         mock.patch.object(m, "_state_lock"), \
         mock.patch.object(m, "_keep_patterns", return_value=[]), \
         mock.patch.object(m, "_visible_tab_ids", return_value=set()), \
         mock.patch.object(m, "_close_target",
                           side_effect=lambda tid: closes.append(tid) or True), \
         mock.patch.object(m, "_target_openers", return_value=None), \
         mock.patch.object(m, "_load_hygiene",
                           return_value={"tabs_before": [{"id": "CCC41E0D"}]}), \
         mock.patch.object(m, "_save_hygiene"), \
         mock.patch.object(m, "_log", side_effect=logs.append), \
         mock.patch.object(m.time, "sleep"):
        m._PROC.update(proc)
        out = m._restore_on_exit()
    return out, closes, logs


class TestF6SpareVsAgentTab(ProcGuard):
    def test_f6_repro_spare_blank_survives_agent_tab_closes(self):
        # Frozen snapshot: tabs_before=[CCC41E0D] (dead since 08:50Z).
        # Live: [spare newtab 8AB1B89F (post-snapshot, unattributed),
        # agent content tab 937C566E]. Old order closed 8... first
        # and spared the agent tab; F6 must close the agent tab and
        # spare the blank — final census 1 blank, not 1 content tab.
        state = {"tabs": {}, "seen": {}, "created": [], "managed": None}
        proc = {"own_tab": "937C566E", "navigated": True, "clicked": True,
                "snapshot_taken": True, "tabs_before": ["CCC41E0D"]}
        out, closes, logs = _restore(
            [[SPARE_PAGE, AGENT_PAGE], [SPARE_PAGE], [SPARE_PAGE]],
            proc, state)
        self.assertEqual(closes, ["937C566E"],
                         f"close order wrong: {closes}")
        self.assertEqual(out["closed"], [THREADS_URL])
        self.assertEqual(out["closed_verified"], [THREADS_URL])
        self.assertEqual(out["still_open"], [])
        self.assertEqual(out["remaining"], ["chrome://newtab/"])
        self.assertEqual(out["remaining_count"], 1)
        self.assertEqual(out["skipped"], "last page tab spared")
        self.assertTrue(any("exit closed tab" in l and THREADS_URL in l
                            for l in logs), f"no close line in: {logs}")
        self.assertTrue(any("exit close skipped (last page tab): 8AB1B89F"
                            in l for l in logs),
                        f"blank not spared by guard in: {logs}")

    def test_f6_via_tool_browser_done(self):
        # Same shape through the tool path (tidy + lock release
        # stubbed; the close itself runs the real _restore_on_exit).
        state = {"tabs": {}, "seen": {}, "created": [], "managed": None}
        with mock.patch.object(m, "_tidy_tabs", return_value=0), \
             mock.patch.object(m, "_d44_release_lock"), \
             mock.patch.object(
                 m, "_list_pages",
                 side_effect=[[SPARE_PAGE, AGENT_PAGE], [SPARE_PAGE],
                              [SPARE_PAGE]]), \
             mock.patch.object(m, "_load_state", return_value=state), \
             mock.patch.object(m, "_save_state"), \
             mock.patch.object(m, "_state_lock"), \
             mock.patch.object(m, "_keep_patterns", return_value=[]), \
             mock.patch.object(m, "_visible_tab_ids", return_value=set()), \
             mock.patch.object(m, "_close_target", return_value=True), \
             mock.patch.object(m, "_load_hygiene",
                               return_value={"tabs_before":
                                             [{"id": "CCC41E0D"}]}), \
             mock.patch.object(m, "_save_hygiene"), \
             mock.patch.object(m, "_log"), \
             mock.patch.object(m.time, "sleep"):
            m._PROC["own_tab"] = "937C566E"
            m._PROC["navigated"] = True
            m._PROC["clicked"] = True
            m._PROC["snapshot_taken"] = True
            m._PROC["tabs_before"] = ["CCC41E0D"]
            r = m.tool_browser_done({})
        self.assertTrue(r["ok"])
        self.assertEqual(r["closed"], [THREADS_URL])
        self.assertEqual(r["closed_verified"], [THREADS_URL])
        self.assertEqual(r["remaining"], ["chrome://newtab/"])
        self.assertEqual(r["remaining_count"], 1)
        self.assertEqual(r["skipped"], "last page tab spared")


class TestF6LeakSemanticsUnchanged(ProcGuard):
    def test_p1_content_and_blank_leaks_still_close(self):
        # P1 (re-run): own content tab + a background content leak +
        # a background blank leak, baseline present. Content closes
        # first, the blank leak closes too (2 page tabs remain at its
        # turn, so the guard does not spare it) — final census is the
        # baseline newtab only.
        leak = {"id": "t-leak", "url": "https://example.org",
                "title": "Leak"}
        bleak = {"id": "t-bleak", "url": "about:blank", "title": ""}
        own = {"id": "t-own", "url": "https://example.com",
               "title": "Example"}
        pages = [BASE_PAGE, own, leak, bleak]
        state = {"tabs": {}, "seen": {"t-leak": MY_PID, "t-bleak": MY_PID},
                 "created": ["t-own", "t-leak"], "managed": None}
        proc = {"own_tab": "t-own", "navigated": True, "clicked": True,
                "snapshot_taken": True, "tabs_before": ["t-base"]}
        out, closes, logs = _restore(
            [pages, [BASE_PAGE], [BASE_PAGE]], proc, state)
        # Content first (by tid), blank leak last — and it still closes.
        self.assertEqual(closes, ["t-leak", "t-own", "t-bleak"],
                         f"close order wrong: {closes}")
        self.assertEqual(out["closed"],
                         ["https://example.org", "https://example.com",
                          "about:blank"])
        # closed_verified is in sorted-tid order (t-bleak, t-leak, t-own).
        self.assertEqual(out["closed_verified"],
                         ["about:blank", "https://example.org",
                          "https://example.com"])
        self.assertEqual(out["still_open"], [])
        self.assertEqual(out["remaining"], ["chrome://newtab/"])
        self.assertEqual(out["remaining_count"], 1)
        self.assertIsNone(out["skipped"])

    def test_blanks_only_still_close_down_to_baseline(self):
        # Both candidates blank: they still close (no content tab to
        # prefer), down to the baseline newtab.
        b1 = {"id": "t-b1", "url": "about:blank", "title": ""}
        b2 = {"id": "t-b2", "url": "about:blank", "title": ""}
        pages = [BASE_PAGE, b1, b2]
        state = {"tabs": {}, "seen": {"t-b2": MY_PID},
                 "created": ["t-b1"], "managed": None}
        proc = {"own_tab": "t-b1", "navigated": True, "clicked": False,
                "snapshot_taken": True, "tabs_before": ["t-base"]}
        out, closes, logs = _restore(
            [pages, [BASE_PAGE], [BASE_PAGE]], proc, state)
        self.assertEqual(closes, ["t-b1", "t-b2"])
        self.assertEqual(out["remaining"], ["chrome://newtab/"])
        self.assertEqual(out["remaining_count"], 1)
        self.assertIsNone(out["skipped"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
