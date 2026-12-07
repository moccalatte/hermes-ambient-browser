#!/usr/bin/env python3
"""Unit tests for scripts/chrome-reap-orphans.py (Fase Perbaikan W-D
butir 25 — auto-reap renderer yatim, fail-closed).

Rules pinned here:
  - --check only reports; a surplus is "surplus-unmapped" and NO pid
    is ever named as a candidate without a tab<->PID map;
  - --reap refuses without a map file, and refuses an incomplete
    map (any "unknown" renderer);
  - with a complete map, only page renderers absent from live+spare,
    ps type "renderer" (never extension-process / main / GPU /
    utility), older than 600 s, are orphans;
  - dry-run never calls os.kill.

Run: python3 tests/test_chrome_reap_144.py
"""
import importlib.util
import unittest
from pathlib import Path
from unittest import mock

FIXES = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "reap144", str(FIXES / "scripts" / "chrome-reap-orphans.py"))
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)

NEWTAB = {"id": "t-new", "type": "page", "url": "chrome://newtab/"}
X_PAGE = {"id": "t-x", "type": "page", "url": "https://x.com/home"}
FRAME = {"id": "t-f1", "type": "iframe", "url": "https://x.com/"}
WORKER = {"id": "t-w1", "type": "service_worker", "url": "https://x.com/"}


def _sys(pid, typ="renderer"):
    return {"id": str(pid), "type": typ, "cpuTime": 1.0}


def _ps(pid, typ="renderer", etime="1-00:00:00"):
    return {"pid": pid, "ppid": 100, "etime": etime, "rss_kb": 60000,
            "type": typ}


class TestClassify144(unittest.TestCase):
    def test_a_clean_one_tab_two_renderers(self):
        rep = r.classify([NEWTAB],
                         [_sys(1, "browser"), _sys(900, "renderer"),
                          _sys(901, "renderer")],
                         [_ps(900), _ps(901)])
        self.assertEqual(rep["verdict"], "clean")
        self.assertEqual(rep["surplus"], 0)
        self.assertEqual(rep["page_renderers"], 2)
        self.assertEqual(rep["expected_max_page_renderers"], 2)

    def test_b_surplus_is_unmapped_and_names_no_pid(self):
        rep = r.classify([NEWTAB],
                         [_sys(900), _sys(901), _sys(902), _sys(903)],
                         [_ps(900), _ps(901), _ps(902), _ps(903)])
        self.assertEqual(rep["verdict"], "surplus-unmapped")
        self.assertEqual(rep["surplus"], 2)
        self.assertNotIn("candidates", rep)
        self.assertNotIn("pids", rep)

    def test_c_extension_renderers_do_not_count(self):
        rep = r.classify([NEWTAB, X_PAGE],
                         [_sys(900), _sys(901), _sys(902)],
                         [_ps(900, "extension-process"), _ps(901), _ps(902)])
        # frames=2, spare 1 -> max 3; page_renderers=2 -> clean.
        self.assertEqual(rep["page_renderers"], 2)
        self.assertEqual(rep["verdict"], "clean")

    def test_d_iframe_and_worker_count_as_frames(self):
        rep = r.classify([NEWTAB, FRAME, WORKER],
                         [_sys(900), _sys(901), _sys(902)],
                         [_ps(900), _ps(901), _ps(902)])
        # 1 page + 1 iframe = 2 frames (service workers need no
        # renderer); max = 2 + 1 spare = 3 -> clean.
        self.assertEqual(rep["frames"], 2)
        self.assertEqual(rep["expected_max_page_renderers"], 3)
        self.assertEqual(rep["verdict"], "clean")


class TestDecideReap144(unittest.TestCase):
    def _report_surplus(self, n_renderers=4):
        pages = [NEWTAB]
        sysinfo = [_sys(900 + i) for i in range(n_renderers)]
        ps = [_ps(900 + i) for i in range(n_renderers)]
        return r.classify(pages, sysinfo, ps), [900 + i for i in range(n_renderers)], \
            {900 + i: _ps(900 + i) for i in range(n_renderers)}

    def test_e_no_map_refuses(self):
        rep, pr, psmap = self._report_surplus()
        orphans, reason = r.decide_reap(rep, pr, psmap, None)
        self.assertEqual(orphans, [])
        self.assertTrue(reason.startswith("refused"))

    def test_f_incomplete_map_refuses(self):
        rep, pr, psmap = self._report_surplus()
        m = {"live": {"900": "chrome://newtab/"}, "spare": [901],
             "unknown": [902, 903]}
        orphans, reason = r.decide_reap(rep, pr, psmap, m)
        self.assertEqual(orphans, [])
        self.assertIn("incomplete", reason)

    def test_g_complete_map_reaps_only_orphan(self):
        rep, pr, psmap = self._report_surplus()
        m = {"live": {"900": "chrome://newtab/"}, "spare": [901],
             "unknown": []}
        orphans, reason = r.decide_reap(rep, pr, psmap, m)
        self.assertEqual(orphans, [902, 903])
        self.assertEqual(reason, "ok")

    def test_h_extension_process_never_reaped(self):
        rep, pr, psmap = self._report_surplus()
        psmap[902] = _ps(902, "extension-process")
        m = {"live": {"900": "chrome://newtab/"}, "spare": [901],
             "unknown": []}
        orphans, reason = r.decide_reap(rep, pr, psmap, m)
        self.assertEqual(orphans, [903])

    def test_i_young_renderer_never_reaped(self):
        rep, pr, psmap = self._report_surplus()
        psmap[902] = _ps(902, "renderer", etime="00:01:40")
        m = {"live": {"900": "chrome://newtab/"}, "spare": [901],
             "unknown": []}
        orphans, reason = r.decide_reap(rep, pr, psmap, m)
        self.assertEqual(orphans, [903])


class TestEtime144(unittest.TestCase):
    def test_j_parse(self):
        self.assertEqual(r.parse_etime("00:01:40"), 100)
        self.assertEqual(r.parse_etime("1-00:00:00"), 86400)
        self.assertEqual(r.parse_etime("2-03:03:12"), 2 * 86400 + 3 * 3600 + 3 * 60 + 12)
        self.assertEqual(r.parse_etime("09:13"), 9 * 60 + 13)
        self.assertEqual(r.parse_etime("bogus"), -1)


class TestReapSafety144(unittest.TestCase):
    def test_k_dry_run_never_kills(self):
        with mock.patch.object(r.os, "kill",
                               side_effect=AssertionError("os.kill called")):
            out = r.reap_pids([902, 903], confirm=False, ps_procs=[])
        self.assertEqual(out, [{"pid": 902, "signalled": False, "gone": False},
                               {"pid": 903, "signalled": False, "gone": False}])

    def test_l_reap_without_map_file_refuses(self):
        self.assertEqual(r.main(["--reap"]), 3)


if __name__ == "__main__":
    unittest.main(verbosity=1)
