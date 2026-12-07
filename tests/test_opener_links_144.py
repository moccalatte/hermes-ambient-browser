#!/usr/bin/env python3
"""Unit tests for ambient-browser MCP v1.4.4 (Fase Perbaikan W-D butir
23/24 — opener-link persistence).

The leak: Target.getTargets only reports openerId while the opener
tab is still alive. Once the opener closes first (cron, an earlier
browser_done, the last-page guard sparing the child), its
click-children become unattributed and leak forever — every closer
spares them, and once a later session snapshots them they are
baseline-protected as Dre's. Fix: _tidy_tabs records the proven link
at claim time in STATE "opener_links" {child: {opener, owner, url,
ts}} — only when the live opener IS this process's own tab — and the
exit path / tidy dead-owner close / _skip_reason accept that
persisted link as proof when the live opener is gone, provided the
tab's URL is unchanged since the claim and the link is <24 h old.

Covers, with a stubbed CDP layer (no Chrome, no network):
  (a) _opener_link_proves: match / wrong opener / changed URL /
      expired / future / missing ts / non-dict;
  (b) _prune_opener_links: drops dead-child + expired; caps at 200;
  (c) _opener_veto with link: overrides the veto for mine +
      dead-owner, but not when the URL changed or the link is stale;
  (d) _cleanup_candidates with links: dead-owner child with live
      opener None closes via link, spares without it;
  (e) _skip_reason mirror: link -> candidate (None), no link ->
      "opener-not-mine";
  (f) _tidy_tabs integration: claim records the link in saved state;
      a later tidy with the opener gone closes the child via link
      and prunes the link;
  (g) _restore_on_exit integration: R5-A1 run-1 replay — own tab
      already closed by cron, child survives on the live-opener veto
      without a link, closes with one (audit "(opener-link)").

Run: python3 tests/test_opener_links_144.py
"""
import importlib.util
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

FIXES = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "mcp144", str(FIXES / "ambient-browser-mcp.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

DEAD_PID = "999991"  # never a live pid in the test run
LIVE_PID = str(os.getpid())
OWN = "t-own"
DEAD_OWN = "t-deadown"
CHILD = "t-child"
URL = "https://example.org/"


def _now_iso(minutes_ago=0):
    return (datetime.now(timezone.utc)
            - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _link(opener=DEAD_OWN, url=URL, minutes_ago=5):
    return {"opener": opener, "owner": DEAD_PID, "url": url,
            "ts": _now_iso(minutes_ago)}


BASE_PAGE = {"id": "t-base", "url": "chrome://newtab/", "title": "New Tab"}
OWN_PAGE = {"id": OWN, "url": "https://example.com", "title": "Example"}
CHILD_PAGE = {"id": CHILD, "url": URL, "title": "Child"}


class TestLinkProves144(unittest.TestCase):
    def test_a_match_proves(self):
        self.assertTrue(m._opener_link_proves(_link(), {DEAD_OWN}, URL))

    def test_a_wrong_opener_proves_nothing(self):
        self.assertFalse(m._opener_link_proves(_link(opener="t-other"),
                                               {DEAD_OWN}, URL))

    def test_a_changed_url_proves_nothing(self):
        # Dre navigated the tab: it may be his now.
        self.assertFalse(m._opener_link_proves(_link(), {DEAD_OWN},
                                               "https://example.net/"))

    def test_a_expired_link_proves_nothing(self):
        self.assertFalse(m._opener_link_proves(_link(minutes_ago=25 * 60),
                                               {DEAD_OWN}, URL))

    def test_a_future_ts_proves_nothing(self):
        link = _link()
        link["ts"] = _now_iso(minutes_ago=-5)
        self.assertFalse(m._opener_link_proves(link, {DEAD_OWN}, URL))

    def test_a_missing_ts_proves_nothing(self):
        link = _link()
        del link["ts"]
        self.assertFalse(m._opener_link_proves(link, {DEAD_OWN}, URL))

    def test_a_non_dict_proves_nothing(self):
        for bad in (None, "x", 42, []):
            self.assertFalse(m._opener_link_proves(bad, {DEAD_OWN}, URL))


class TestPruneLinks144(unittest.TestCase):
    def test_b_drops_dead_child_and_expired(self):
        links = {
            "t-live": _link(minutes_ago=5),
            "t-gone": _link(minutes_ago=5),
            "t-old": _link(minutes_ago=25 * 60),
        }
        out = m._prune_opener_links(links, {"t-live", "t-old"})
        self.assertEqual(set(out), {"t-live"})

    def test_b_caps_at_200_oldest_first(self):
        links = {f"t-{i:03d}": _link(minutes_ago=i)
                 for i in range(205)}
        out = m._prune_opener_links(links, set(links))
        self.assertEqual(len(out), 200)
        # The 5 oldest (largest minutes_ago) are dropped.
        self.assertNotIn("t-204", out)
        self.assertNotIn("t-200", out)
        self.assertIn("t-000", out)


class TestVetoWithLink144(unittest.TestCase):
    def test_c_mine_link_overrides_missing_opener(self):
        # Own tab already closed; live opener is None; link proves it.
        self.assertFalse(m._opener_veto(
            CHILD, LIVE_PID, LIVE_PID, {OWN}, {}, {CHILD: None},
            opener_links={CHILD: _link(opener=OWN)}, url=URL))

    def test_c_mine_link_url_changed_still_vetoes(self):
        self.assertTrue(m._opener_veto(
            CHILD, LIVE_PID, LIVE_PID, {OWN}, {}, {CHILD: None},
            opener_links={CHILD: _link(opener=OWN)},
            url="https://example.net/"))

    def test_c_dead_owner_link_overrides(self):
        self.assertFalse(m._opener_veto(
            CHILD, DEAD_PID, LIVE_PID, None, {DEAD_PID: DEAD_OWN},
            {CHILD: None}, opener_links={CHILD: _link()}, url=URL))

    def test_c_dead_owner_no_link_still_vetoes(self):
        self.assertTrue(m._opener_veto(
            CHILD, DEAD_PID, LIVE_PID, None, {DEAD_PID: DEAD_OWN},
            {CHILD: None}))

    def test_c_dead_owner_expired_link_still_vetoes(self):
        self.assertTrue(m._opener_veto(
            CHILD, DEAD_PID, LIVE_PID, None, {DEAD_PID: DEAD_OWN},
            {CHILD: None},
            opener_links={CHILD: _link(minutes_ago=25 * 60)}, url=URL))


class TestCleanupWithLink144(unittest.TestCase):
    def _cands(self, openers, links):
        return m._cleanup_candidates(
            live_ids={"t-base", CHILD}, before_ids={"t-base"},
            own_tab=None, seen={CHILD: DEAD_PID},
            tabs_by_pid={DEAD_PID: DEAD_OWN}, my_pid=LIVE_PID,
            clicked=True, blank_ids=set(), visible_ids=set(),
            openers=openers, opener_links=links,
            url_by_tid={CHILD: URL})

    def test_d_dead_child_opener_gone_closes_via_link(self):
        out = self._cands({CHILD: None}, {CHILD: _link()})
        self.assertIn(CHILD, out)

    def test_d_dead_child_opener_gone_spares_without_link(self):
        out = self._cands({CHILD: None}, {})
        self.assertNotIn(CHILD, out)

    def test_d_dead_child_link_url_changed_spares(self):
        # Same link, but the live tab navigated away: the link proves
        # nothing anymore, so the child survives.
        out2 = m._cleanup_candidates(
            live_ids={"t-base", CHILD}, before_ids={"t-base"},
            own_tab=None, seen={CHILD: DEAD_PID},
            tabs_by_pid={DEAD_PID: DEAD_OWN}, my_pid=LIVE_PID,
            clicked=True, blank_ids=set(), visible_ids=set(),
            openers={CHILD: None}, opener_links={CHILD: _link()},
            url_by_tid={CHILD: "https://example.net/"})
        self.assertNotIn(CHILD, out2)


class TestSkipReasonWithLink144(unittest.TestCase):
    def test_e_link_is_a_candidate(self):
        self.assertIsNone(m._skip_reason(
            CHILD, URL, {"t-base"}, [], set(), set(), DEAD_PID,
            LIVE_PID, True, set(), openers={CHILD: None},
            tabs_by_pid={DEAD_PID: DEAD_OWN},
            opener_links={CHILD: _link()}))

    def test_e_no_link_is_opener_not_mine(self):
        self.assertEqual(m._skip_reason(
            CHILD, URL, {"t-base"}, [], set(), set(), DEAD_PID,
            LIVE_PID, True, set(), openers={CHILD: None},
            tabs_by_pid={DEAD_PID: DEAD_OWN}), "opener-not-mine")


class ProcGuard(unittest.TestCase):
    def setUp(self):
        self._saved_proc = dict(m._PROC)

    def tearDown(self):
        m._PROC.clear()
        m._PROC.update(self._saved_proc)


def _tidy(pages, proc, state, openers, hygiene=None, close_map=None):
    """Run _tidy_tabs stubbed; return (closed_count, closed_tids, logs, saved)."""
    closed = []
    saved = {}

    def fake_close(tid):
        closed.append(tid)
        return (close_map or {}).get(tid, True)

    logs = []
    with mock.patch.object(m, "_list_pages", return_value=list(pages)), \
         mock.patch.object(m, "_load_state", return_value=state), \
         mock.patch.object(m, "_save_state",
                           side_effect=lambda s: saved.update(s)), \
         mock.patch.object(m, "_state_lock"), \
         mock.patch.object(m, "_keep_patterns", return_value=[]), \
         mock.patch.object(m, "_close_target", side_effect=fake_close), \
         mock.patch.object(m, "_load_hygiene",
                           return_value=(hygiene or {})), \
         mock.patch.object(m, "_target_openers", return_value=openers), \
         mock.patch.object(m, "_log", side_effect=logs.append):
        m._PROC.update(proc)
        n = m._tidy_tabs()
    return n, closed, logs, saved


def _restore(pages_seq, proc, state, openers):
    """Run _restore_on_exit stubbed; return (out, closes, logs)."""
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
         mock.patch.object(m, "_load_hygiene",
                           return_value={"tabs_before": [{"id": "t-base"}]}), \
         mock.patch.object(m, "_save_hygiene"), \
         mock.patch.object(m, "_target_openers", return_value=openers), \
         mock.patch.object(m, "_log", side_effect=logs.append), \
         mock.patch.object(m.time, "sleep"):
        m._PROC.update(proc)
        out = m._restore_on_exit()
    return out, closes, logs


class TestTidyLink144(ProcGuard):
    def test_f_claim_records_link(self):
        state = {"tabs": {}, "seen": {}, "created": [OWN], "managed": None}
        proc = {"own_tab": OWN, "snapshot_taken": True,
                "tabs_before": ["t-base"], "clicked": True,
                "navigated": True}
        n, closed, logs, saved = _tidy(
            [BASE_PAGE, OWN_PAGE, CHILD_PAGE], proc, state, {CHILD: OWN})
        self.assertIn(CHILD, saved.get("seen", {}))
        link = (saved.get("opener_links") or {}).get(CHILD)
        self.assertIsNotNone(link, f"no link recorded: {saved}")
        self.assertEqual(link["opener"], OWN)
        self.assertEqual(link["url"], URL)
        self.assertEqual(closed, [])

    def test_f_later_tidy_closes_via_link_after_opener_died(self):
        # First tidy recorded the link (same shape as test_f).
        link = _link(opener=DEAD_OWN)
        state = {"tabs": {DEAD_PID: DEAD_OWN}, "seen": {CHILD: DEAD_PID},
                 "created": [DEAD_OWN], "managed": None,
                 "opener_links": {CHILD: link}}
        proc = {"own_tab": "t-own2", "snapshot_taken": True,
                "tabs_before": ["t-base"], "clicked": False,
                "navigated": True}
        n, closed, logs, saved = _tidy(
            [BASE_PAGE, CHILD_PAGE], proc, state, {CHILD: None})
        self.assertEqual(closed, [CHILD])
        self.assertTrue(any("+opener-link" in l for l in logs),
                        f"no +opener-link audit in: {logs}")
        # The link is pruned at save: its child is gone.
        self.assertNotIn(CHILD, saved.get("opener_links") or {})

    def test_f_no_link_still_spares(self):
        state = {"tabs": {DEAD_PID: DEAD_OWN}, "seen": {CHILD: DEAD_PID},
                 "created": [DEAD_OWN], "managed": None}
        proc = {"own_tab": "t-own2", "snapshot_taken": True,
                "tabs_before": ["t-base"], "clicked": False,
                "navigated": True}
        n, closed, logs, saved = _tidy(
            [BASE_PAGE, CHILD_PAGE], proc, state, {CHILD: None})
        self.assertEqual(closed, [])
        self.assertTrue(any("opener-not-mine" in l for l in logs),
                        f"no opener-not-mine spare in: {logs}")


class TestRestoreLink144(ProcGuard):
    def _proc(self):
        # Own tab already gone (cron closed it); this exit only ever
        # sees the base tab + the orphan child.
        return {"own_tab": None, "navigated": True, "clicked": True,
                "snapshot_taken": True, "tabs_before": ["t-base"],
                "created_here": []}

    def test_g_run1_replay_closes_via_link(self):
        # R5-A1 run 1, 2026-12-04 07:40Z: cron closed own tab B; the
        # child survived as unattributed. With the link it closes.
        state = {"tabs": {DEAD_PID: DEAD_OWN}, "seen": {CHILD: DEAD_PID},
                 "created": [DEAD_OWN], "managed": None,
                 "opener_links": {CHILD: _link()}}
        pages = [BASE_PAGE, CHILD_PAGE]
        out, closes, logs = _restore(
            [pages, [BASE_PAGE], [BASE_PAGE]], self._proc(), state,
            {CHILD: None})
        self.assertEqual(closes, [CHILD])
        self.assertEqual(out["remaining"], ["chrome://newtab/"])
        self.assertTrue(any("(opener-link)" in l for l in logs),
                        f"no (opener-link) audit in: {logs}")

    def test_g_run1_replay_spares_without_link(self):
        state = {"tabs": {DEAD_PID: DEAD_OWN}, "seen": {CHILD: DEAD_PID},
                 "created": [DEAD_OWN], "managed": None}
        pages = [BASE_PAGE, CHILD_PAGE]
        out, closes, logs = _restore(
            [pages, [BASE_PAGE, CHILD_PAGE], [BASE_PAGE, CHILD_PAGE]],
            self._proc(), state, {CHILD: None})
        self.assertEqual(closes, [])
        self.assertEqual(out["remaining"],
                         ["chrome://newtab/", URL])
        self.assertTrue(any("reason=opener-not-mine" in l for l in logs),
                        f"no opener-not-mine line in: {logs}")


if __name__ == "__main__":
    unittest.main(verbosity=1)
