#!/usr/bin/env python3
"""Unit tests for ambient-browser MCP v1.4.0 (Ronde 3 R3-5 — mid-turn
discriminator: a tab Dre opens MID-turn while the agent is clicking
must never be claimed or closed).

The discriminator is the tab's opener (CDP Target.getTargets):
a tab opened FROM this process's own tab has openerId == own_tab;
a tab Dre opened has openerId None (Ctrl+T / typed URL / /json/new)
or another tab's id (a link in his own tab). Proven live 2026-12-04:
a physical click on a target=_blank link opened a tab with
openerId == the clicked tab; /json/new tabs report openerId None.

Covers, with a stubbed CDP layer (no Chrome, no network):
  (a) _claimable_new_tab: opener==own claims (clicked or not);
      opener==other / None never claims; opener unknown falls back
      to the v1.3.9 clicked-gate; blank always claims; no own tab
      never claims;
  (b) _opener_veto: mine/dead-owner/neutral cases;
  (c) _cleanup_candidates with openers: opener enforced for mine +
      dead-owner, cross-session own tabs, blank never vetoed,
      openers None keeps v1.3.9 behavior;
  (d) _skip_reason mirror: "opener-not-mine";
  (e) _orphan_candidates + _sweep_orphans: baseline never swept,
      including the live stale-claim shape (seen{newtab: dead pid});
  (f) _tidy_tabs integration: mid-turn Dre tab never claimed while
      the agent's own click-opened tab is; dead-owner tidy veto;
  (g) _restore_on_exit integration: mid-turn Dre tab survives while
      own + click-opened tabs close; a fallback mis-claim (seen
      written while the opener signal was unavailable) is repaired
      at the exit gate instead of killing the tab.

Run: python3 tests/test_mcp_exit_140.py
"""
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

FIXES = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "mcp140", str(FIXES / "ambient-browser-mcp.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

DEAD_PID = "999991"  # never a live pid in the test run
LIVE_PID = str(os.getpid())
OWN = "t-own"
OTHER_TAB = "t-other-tab"
DEAD_OWN = "t-deadown"  # a dead process's own tab id


class TestClaimableNewTab140(unittest.TestCase):
    def test_a_opener_is_own_claims(self):
        # The opener IS the proof — the clicked flag is irrelevant
        # once the opener is known.
        for clicked in (False, True):
            self.assertTrue(m._claimable_new_tab(
                "https://example.org", OWN, OWN, clicked, True))

    def test_a_opener_other_tab_never_claims(self):
        for clicked in (False, True):
            self.assertFalse(m._claimable_new_tab(
                "https://example.org", OTHER_TAB, OWN, clicked, True))

    def test_a_opener_none_never_claims(self):
        # Ctrl+T / typed URL / /json/new — Dre's tab, whatever clicked.
        for clicked in (False, True):
            self.assertFalse(m._claimable_new_tab(
                "https://example.org", None, OWN, clicked, True))

    def test_a_opener_unknown_falls_back_to_clicked_gate(self):
        # Degraded mode: Target.getTargets unreadable -> v1.3.9.
        self.assertTrue(m._claimable_new_tab(
            "https://example.org", None, OWN, True, False))
        self.assertFalse(m._claimable_new_tab(
            "https://example.org", None, OWN, False, False))

    def test_a_blank_always_claims(self):
        for url in ("about:blank", "chrome://newtab/"):
            for clicked in (False, True):
                self.assertTrue(m._claimable_new_tab(
                    url, None, OWN, clicked, True))
                self.assertTrue(m._claimable_new_tab(
                    url, None, OWN, clicked, False))

    def test_a_no_own_tab_never_claims(self):
        self.assertFalse(m._claimable_new_tab(
            "https://example.org", OWN, None, True, True))


class TestOpenerVeto140(unittest.TestCase):
    def test_b_mine_opener_must_be_my_tab(self):
        # opener == one of my own tabs -> no veto.
        self.assertFalse(m._opener_veto(
            "t", LIVE_PID, LIVE_PID, {OWN}, {}, { "t": OWN }))
        self.assertFalse(m._opener_veto(
            "t", LIVE_PID, LIVE_PID, {OWN, "t-old-own"}, {},
            {"t": "t-old-own"}))
        # opener anything else -> veto (a pre-v1.4.0 claim).
        self.assertTrue(m._opener_veto(
            "t", LIVE_PID, LIVE_PID, {OWN}, {}, {"t": OTHER_TAB}))
        self.assertTrue(m._opener_veto(
            "t", LIVE_PID, LIVE_PID, {OWN}, {}, {"t": None}))
        self.assertTrue(m._opener_veto(
            "t", LIVE_PID, LIVE_PID, set(), {}, {"t": OWN}))

    def test_b_dead_owner_opener_must_be_its_own_tab(self):
        tabs_by_pid = {DEAD_PID: DEAD_OWN}
        self.assertFalse(m._opener_veto(
            "t", DEAD_PID, LIVE_PID, None, tabs_by_pid,
            {"t": DEAD_OWN}))
        self.assertTrue(m._opener_veto(
            "t", DEAD_PID, LIVE_PID, None, tabs_by_pid, {"t": None}))
        self.assertTrue(m._opener_veto(
            "t", DEAD_PID, LIVE_PID, None, tabs_by_pid,
            {"t": OTHER_TAB}))
        # No tabs record for the dead owner -> cannot prove it is
        # theirs -> veto (leak, never kill).
        self.assertTrue(m._opener_veto(
            "t", DEAD_PID, LIVE_PID, None, {}, {"t": DEAD_OWN}))

    def test_b_neutral_cases_never_veto(self):
        # Openers unknown -> no veto (v1.3.9 fallback).
        self.assertFalse(m._opener_veto(
            "t", LIVE_PID, LIVE_PID, {OWN}, {}, None))
        # Owner None / live other -> decided elsewhere, not here.
        self.assertFalse(m._opener_veto(
            "t", None, LIVE_PID, {OWN}, {}, {"t": OTHER_TAB}))
        self.assertFalse(m._opener_veto(
            "t", str(os.getppid()), LIVE_PID, {OWN}, {},
            {"t": OTHER_TAB}))
        # Blank tabs are never vetoed.
        self.assertFalse(m._opener_veto(
            "t", LIVE_PID, LIVE_PID, {OWN}, {}, {"t": OTHER_TAB},
            is_blank=True))


class TestCleanupCandidatesOpeners140(unittest.TestCase):
    def test_c_mine_opener_enforced(self):
        base = dict(live_ids={"t"}, before_ids=set(), own_tab=OWN,
                    seen={"t": LIVE_PID}, tabs_by_pid={},
                    my_pid=LIVE_PID, clicked=True, visible_ids=set())
        self.assertIn("t", m._cleanup_candidates(
            **base, openers={"t": OWN}))
        self.assertNotIn("t", m._cleanup_candidates(
            **base, openers={"t": OTHER_TAB}))
        self.assertNotIn("t", m._cleanup_candidates(
            **base, openers={"t": None}))
        # Openers unknown -> v1.3.9 behavior (claim stands).
        self.assertIn("t", m._cleanup_candidates(**base, openers=None))

    def test_c_dead_owner_opener_enforced(self):
        base = dict(live_ids={"t"}, before_ids=set(), own_tab=OWN,
                    seen={"t": DEAD_PID},
                    tabs_by_pid={DEAD_PID: DEAD_OWN},
                    my_pid=LIVE_PID, clicked=False, visible_ids=set())
        self.assertIn("t", m._cleanup_candidates(
            **base, openers={"t": DEAD_OWN}))
        self.assertNotIn("t", m._cleanup_candidates(
            **base, openers={"t": None}))
        self.assertNotIn("t", m._cleanup_candidates(
            **base, openers={"t": OTHER_TAB}))
        self.assertIn("t", m._cleanup_candidates(**base, openers=None))

    def test_c_cross_session_own_tab_still_mine(self):
        # Claimed in an earlier session of this same process: its
        # opener is that session's own tab, kept in own_tab_ids.
        out = m._cleanup_candidates(
            live_ids={"t"}, before_ids=set(), own_tab=OWN,
            seen={"t": LIVE_PID}, tabs_by_pid={}, my_pid=LIVE_PID,
            clicked=True, visible_ids=set(),
            openers={"t": "t-prev-own"},
            own_tab_ids={OWN, "t-prev-own"})
        self.assertIn("t", out)

    def test_c_blank_never_vetoed(self):
        out = m._cleanup_candidates(
            live_ids={"t"}, before_ids=set(), own_tab=OWN,
            seen={"t": DEAD_PID}, tabs_by_pid={DEAD_PID: DEAD_OWN},
            my_pid=LIVE_PID, clicked=False, blank_ids={"t"},
            visible_ids=set(), openers={"t": OTHER_TAB})
        self.assertIn("t", out)

    def test_c_own_tab_closes_whatever_the_opener(self):
        out = m._cleanup_candidates(
            live_ids={"t"}, before_ids=set(), own_tab="t",
            seen={}, tabs_by_pid={}, my_pid=LIVE_PID,
            clicked=False, visible_ids=set(), openers={"t": None})
        self.assertIn("t", out)


class TestSkipReasonOpener140(unittest.TestCase):
    def test_d_opener_not_mine(self):
        # Mine, clicked (so "own-not-clicked" does not fire), wrong
        # opener -> the veto reason.
        self.assertEqual(m._skip_reason(
            "t", "https://example.org", set(), [], set(), set(),
            LIVE_PID, LIVE_PID, True, set(),
            openers={"t": OTHER_TAB}, own_tab=OWN), "opener-not-mine")
        # Dead owner, wrong opener -> same reason.
        self.assertEqual(m._skip_reason(
            "t", "https://example.org", set(), [], set(), set(),
            DEAD_PID, LIVE_PID, False, set(),
            openers={"t": None}, own_tab=OWN,
            tabs_by_pid={DEAD_PID: DEAD_OWN}), "opener-not-mine")

    def test_d_right_opener_is_a_candidate(self):
        self.assertIsNone(m._skip_reason(
            "t", "https://example.org", set(), [], set(), set(),
            LIVE_PID, LIVE_PID, True, set(),
            openers={"t": OWN}, own_tab=OWN))
        self.assertIsNone(m._skip_reason(
            "t", "https://example.org", set(), [], set(), set(),
            DEAD_PID, LIVE_PID, False, set(),
            openers={"t": DEAD_OWN}, own_tab=OWN,
            tabs_by_pid={DEAD_PID: DEAD_OWN}))

    def test_d_openers_unknown_keeps_old_reasons(self):
        # No opener info -> the veto never fires; old reasons stand.
        self.assertEqual(m._skip_reason(
            "t", "https://example.org", set(), [], set(), set(),
            LIVE_PID, LIVE_PID, False, set()), "own-not-clicked")


class TestOrphanBaseline140(unittest.TestCase):
    def test_e_baseline_never_an_orphan_candidate(self):
        # The live stale-claim shape: newtab in seen{} with a dead
        # owner, but in the session baseline.
        out = m._orphan_candidates(
            {"t-base", "t-orph"}, {"t-base": DEAD_PID, "t-orph": None},
            LIVE_PID, before_ids={"t-base"})
        self.assertEqual(out, {"t-orph"})

    def test_e_no_baseline_unchanged(self):
        out = m._orphan_candidates(
            {"t-orph"}, {"t-orph": None}, LIVE_PID)
        self.assertEqual(out, {"t-orph"})


class ProcGuard(unittest.TestCase):
    def setUp(self):
        self._saved_proc = dict(m._PROC)

    def tearDown(self):
        m._PROC.clear()
        m._PROC.update(self._saved_proc)


BASE_PAGE = {"id": "t-base", "url": "chrome://newtab/",
             "title": "New Tab"}
OWN_PAGE = {"id": "t-own", "url": "https://example.com",
            "title": "Example"}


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


class TestTidyMidturn140(ProcGuard):
    def test_f_dre_midturn_never_claimed_agent_tab_claimed(self):
        # The FATAL case, as a unit: while clicked=True, a tab Dre
        # opened (opener None) appears next to a tab the agent's own
        # click opened (opener == own). Only the agent's tab is
        # claimed; Dre's tab never enters seen{}.
        dre = {"id": "t-dre", "url": "https://example.net",
               "title": "Dre"}
        agent = {"id": "t-agent", "url": "https://example.org",
                 "title": "Agent"}
        state = {"tabs": {}, "seen": {}, "created": [], "managed": None}
        proc = {"own_tab": OWN, "snapshot_taken": True,
                "tabs_before": ["t-base"], "clicked": True}
        openers = {"t-base": None, "t-own": None,
                   "t-agent": OWN, "t-dre": None}
        n, closed, logs, saved = _tidy(
            [BASE_PAGE, OWN_PAGE, agent, dre], proc, state, openers)
        self.assertIn("t-agent", saved.get("seen", {}))
        self.assertEqual(saved["seen"]["t-agent"], LIVE_PID)
        self.assertNotIn("t-dre", saved.get("seen", {}))
        self.assertEqual(closed, [])

    def test_f_dead_owner_tidy_veto(self):
        # A dead owner's content tab closes only when its opener is
        # that dead process's own tab — a stale v1.3.9 claim
        # (opener None) is spared and logged, not killed.
        dead = {"id": "t-dead", "url": "https://example.com/dead",
                "title": "Dead"}
        proc = {"own_tab": OWN, "snapshot_taken": True,
                "tabs_before": ["t-base"], "clicked": False}

        def fresh_state():
            # Fresh per sub-case: _tidy_tabs prunes tabs_map entries
            # whose tid is not live, so reusing one state dict across
            # sub-cases would drop the dead owner's own-tab record.
            return {"tabs": {DEAD_PID: DEAD_OWN},
                    "seen": {"t-dead": DEAD_PID},
                    "created": [], "managed": None}

        n, closed, logs, saved = _tidy(
            [BASE_PAGE, OWN_PAGE, dead], proc, fresh_state(),
            {"t-dead": None})
        self.assertEqual(closed, [])
        self.assertTrue(any("opener-not-mine" in l for l in logs),
                        f"no veto line in: {logs}")
        n, closed, logs, saved = _tidy(
            [BASE_PAGE, OWN_PAGE, dead], proc, fresh_state(),
            {"t-dead": DEAD_OWN})
        self.assertEqual(closed, ["t-dead"])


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


class TestRestoreMidturn140(ProcGuard):
    def _proc(self):
        return {"own_tab": OWN, "navigated": True, "clicked": True,
                "snapshot_taken": True, "tabs_before": ["t-base"],
                "created_here": [OWN]}

    def test_g_midturn_dre_survives_agent_closes(self):
        agent = {"id": "t-agent", "url": "https://example.org",
                 "title": "Agent"}
        dre = {"id": "t-dre", "url": "https://example.net",
               "title": "Dre"}
        state = {"tabs": {}, "seen": {"t-agent": LIVE_PID},
                 "created": [OWN, "t-agent"], "managed": None}
        pages = [BASE_PAGE, OWN_PAGE, agent, dre]
        out, closes, logs = _restore(
            [pages, [BASE_PAGE, dre], [BASE_PAGE, dre]],
            self._proc(), state,
            {"t-agent": OWN, "t-dre": None})
        self.assertEqual(sorted(closes), ["t-agent", "t-own"])
        self.assertEqual(sorted(out["closed_verified"]),
                         ["https://example.com", "https://example.org"])
        self.assertEqual(out["remaining"],
                         ["chrome://newtab/", "https://example.net"])
        self.assertEqual(out["remaining_count"], 2)
        self.assertTrue(any("https://example.net" in l and "exit skip" in l
                            for l in logs),
                        f"no skip line for Dre tab in: {logs}")

    def test_g_fallback_misclaim_repaired_at_exit(self):
        # Dre's tab was claimed while the opener signal was down
        # (v1.3.9 clicked-gate fallback wrote seen{t-dre: my_pid}).
        # At exit the opener map is back: opener None != own tab,
        # so the veto repairs the claim instead of killing the tab.
        dre = {"id": "t-dre", "url": "https://example.net",
               "title": "Dre"}
        state = {"tabs": {}, "seen": {"t-dre": LIVE_PID},
                 "created": [OWN], "managed": None}
        pages = [BASE_PAGE, OWN_PAGE, dre]
        out, closes, logs = _restore(
            [pages, [BASE_PAGE, dre], [BASE_PAGE, dre]],
            self._proc(), state, {"t-dre": None})
        self.assertEqual(closes, ["t-own"])
        self.assertEqual(out["remaining"],
                         ["chrome://newtab/", "https://example.net"])
        self.assertTrue(any("reason=opener-not-mine" in l for l in logs),
                        f"no opener-not-mine line in: {logs}")


class TestSweepBaseline140(ProcGuard):
    def test_e_sweep_never_closes_baseline_stale_claim(self):
        # The live shape that motivated (c): the newtab sits in
        # seen{} with a dead owner (v1.3.9 claim, pid 3873505), and
        # the just-taken baseline lists it. The sweep must close
        # only the genuine orphan.
        state = {"tabs": {}, "seen": {"t-base": DEAD_PID},
                 "created": ["t-orphan"], "managed": None}
        pages = [
            {"id": "t-base", "url": "chrome://newtab/",
             "title": "New Tab"},
            {"id": "t-orphan", "url": "https://example.org",
             "title": "Orphan"},
        ]
        closed = []
        with mock.patch.object(m, "_list_pages", return_value=pages), \
             mock.patch.object(m, "_load_state", return_value=state), \
             mock.patch.object(m, "_load_hygiene", return_value={
                 "tabs_before": [{"id": "t-base",
                                 "url": "chrome://newtab/"}],
                 "created_by_agent": []}), \
             mock.patch.object(m, "_state_lock"), \
             mock.patch.object(m, "_keep_patterns", return_value=[]), \
             mock.patch.object(m, "_visible_tab_ids", return_value=set()), \
             mock.patch.object(m, "_close_target",
                               side_effect=lambda tid: closed.append(tid) or True), \
             mock.patch.object(m, "_log"):
            m._PROC["own_tab"] = None
            got = m._sweep_orphans()
        self.assertEqual(closed, ["t-orphan"])
        self.assertEqual(got, ["https://example.org"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
