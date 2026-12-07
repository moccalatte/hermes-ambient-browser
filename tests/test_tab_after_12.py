#!/usr/bin/env python3
"""Unit tests for hook mayo-tab-after v1.2 (Fase Perbaikan W-D butir 23
— opener-orphan-link).

The hook reads the same STATE "opener_links" the MCP v1.4.4 writes:
a click-child is closed as "opener-orphan-link" when the link names
an own tab whose owner pid is DEAD, the tab's URL is unchanged since
the link was recorded, and the link is <24 h old — even though the
live opener signal is gone (the opener tab already closed). Without
a link, with a changed URL, or with an expired link, the tab is
spared (leak, never kill). Baseline / keep-list / last-page guards
still win over the link.

Run: python3 tests/test_tab_after_12.py
"""
import importlib.util
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

FIXES = Path(__file__).resolve().parent.parent
HOOK_PATH = FIXES / "scripts" / "mayo-tab-after.py"
if not HOOK_PATH.exists():
    # Standalone copy next to this test file (w-d/ working dir).
    HOOK_PATH = Path(__file__).resolve().parent / "mayo-tab-after.py"
spec = importlib.util.spec_from_file_location("tab_after_12", str(HOOK_PATH))
h = importlib.util.module_from_spec(spec)
spec.loader.exec_module(h)

DEAD_PID = "999991"  # never a live pid in the test run
LIVE_PID = str(os.getpid())
OWN_DEAD = "t-deadown"
OWN_LIVE = "t-ownlive"
CHILD = "t-child"
URL = "https://example.org/"


def _now_iso(minutes_ago=0):
    return (datetime.now(timezone.utc)
            - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _link(opener=OWN_DEAD, url=URL, minutes_ago=5):
    return {"opener": opener, "url": url, "ts": _now_iso(minutes_ago)}


def _reg(tabs_by_pid=None, seen=None, links=None):
    return {"tabs_by_pid": tabs_by_pid or {}, "seen": seen or {},
            "created": set(), "hygiene_created": set(),
            "opener_links": links or {}}


BASE = {"id": "t-base", "url": "chrome://newtab/", "title": "New Tab"}
CHILD_PAGE = {"id": CHILD, "url": URL, "title": "Child"}


class TestLinkFresh12(unittest.TestCase):
    def test_fresh_and_expired(self):
        self.assertTrue(h._link_fresh(_link(minutes_ago=5)))
        self.assertTrue(h._link_fresh(_link(minutes_ago=23 * 60)))
        self.assertFalse(h._link_fresh(_link(minutes_ago=25 * 60)))
        self.assertFalse(h._link_fresh({}))
        self.assertFalse(h._link_fresh({"ts": "bukan-tanggal"}))


class TestDecideLink12(unittest.TestCase):
    def test_a_run1_replay_closes_via_link(self):
        # R5-A1 run 1: cron closed own tab B at 07:40Z; the child was
        # spared as unattributed at 07:44Z. With the link it closes.
        reg = _reg(tabs_by_pid={DEAD_PID: OWN_DEAD},
                   seen={CHILD: DEAD_PID},
                   links={CHILD: _link()})
        to_close, spared, kept, reasons = h.decide_closes(
            [BASE, CHILD_PAGE], {"t-base"}, [],
            openers={CHILD: None}, registry=reg)
        self.assertEqual([t["id"] for t in to_close], [CHILD])
        self.assertEqual(reasons[CHILD], "close:opener-orphan-link")

    def test_b_no_link_still_spares(self):
        reg = _reg(tabs_by_pid={DEAD_PID: OWN_DEAD},
                   seen={CHILD: DEAD_PID})
        to_close, spared, kept, reasons = h.decide_closes(
            [BASE, CHILD_PAGE], {"t-base"}, [],
            openers={CHILD: None}, registry=reg)
        self.assertEqual(to_close, [])
        self.assertEqual(reasons[CHILD], "spare:seen-opener-mismatch")

    def test_c_changed_url_spares(self):
        # Dre navigated the orphan child: it may be his now.
        reg = _reg(tabs_by_pid={DEAD_PID: OWN_DEAD},
                   seen={CHILD: DEAD_PID},
                   links={CHILD: _link()})
        moved = {"id": CHILD, "url": "https://example.net/",
                 "title": "Moved"}
        to_close, spared, kept, reasons = h.decide_closes(
            [BASE, moved], {"t-base"}, [],
            openers={CHILD: None}, registry=reg)
        self.assertEqual(to_close, [])
        self.assertEqual(reasons[CHILD], "spare:seen-opener-mismatch")

    def test_d_expired_link_spares(self):
        reg = _reg(tabs_by_pid={DEAD_PID: OWN_DEAD},
                   seen={CHILD: DEAD_PID},
                   links={CHILD: _link(minutes_ago=25 * 60)})
        to_close, spared, kept, reasons = h.decide_closes(
            [BASE, CHILD_PAGE], {"t-base"}, [],
            openers={CHILD: None}, registry=reg)
        self.assertEqual(to_close, [])

    def test_e_degraded_mode_link_still_closes(self):
        # Target.getTargets failed entirely (openers None): the link
        # is STATE proof, not a live signal, so it still applies.
        reg = _reg(tabs_by_pid={DEAD_PID: OWN_DEAD},
                   seen={CHILD: DEAD_PID},
                   links={CHILD: _link()})
        to_close, spared, kept, reasons = h.decide_closes(
            [BASE, CHILD_PAGE], {"t-base"}, [],
            openers=None, registry=reg)
        self.assertEqual([t["id"] for t in to_close], [CHILD])
        self.assertEqual(reasons[CHILD], "close:opener-orphan-link")

    def test_f_link_to_live_owner_never_closes(self):
        # The link names an own tab whose process is still alive:
        # that session owns the child, not this hook.
        reg = _reg(tabs_by_pid={LIVE_PID: OWN_LIVE},
                   links={CHILD: _link(opener=OWN_LIVE)})
        to_close, spared, kept, reasons = h.decide_closes(
            [BASE, CHILD_PAGE], {"t-base"}, [],
            openers={CHILD: OWN_LIVE}, registry=reg)
        self.assertEqual(to_close, [])
        self.assertEqual(reasons[CHILD], "spare:opener-live")

    def test_g_baseline_and_keep_win_over_link(self):
        reg = _reg(tabs_by_pid={DEAD_PID: OWN_DEAD},
                   seen={CHILD: DEAD_PID},
                   links={CHILD: _link()})
        # In baseline: not a candidate at all.
        to_close, _, _, reasons = h.decide_closes(
            [BASE, CHILD_PAGE], {"t-base", CHILD}, [],
            openers={CHILD: None}, registry=reg)
        self.assertEqual(to_close, [])
        self.assertNotIn(CHILD, reasons)
        # Keep-list match: not a candidate either.
        to_close, _, _, reasons = h.decide_closes(
            [BASE, CHILD_PAGE], {"t-base"}, ["example.org"],
            openers={CHILD: None}, registry=reg)
        self.assertEqual(to_close, [])
        self.assertNotIn(CHILD, reasons)

    def test_h_live_opener_still_wins_over_link(self):
        # Normal opener-orphan path is untouched by the link rule.
        reg = _reg(tabs_by_pid={DEAD_PID: OWN_DEAD})
        to_close, _, _, reasons = h.decide_closes(
            [BASE, CHILD_PAGE], {"t-base"}, [],
            openers={CHILD: OWN_DEAD}, registry=reg)
        self.assertEqual([t["id"] for t in to_close], [CHILD])
        self.assertEqual(reasons[CHILD], "close:opener-orphan")


if __name__ == "__main__":
    unittest.main(verbosity=1)
