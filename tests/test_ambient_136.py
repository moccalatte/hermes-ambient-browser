#!/usr/bin/env python3
"""Unit tests for ambient-browser MCP v1.3.6 (D44-tab-close: turn lock
enforced in the server + verified closed[] + sweep legacy guard +
per-tab skip-reason audit log).

Covers, with a stubbed CDP layer (no Chrome, no network):
  L1  _reconcile_closed (§5.2): close attempts split into
      closed_verified (id gone from the re-list) and still_open (id
      still listed) — including a duplicate-URL pair where only one
      twin closed.
  L2  _skip_reason (§5.5): before / keep-list / visible / live-other /
      own-not-clicked; None for a real close candidate.
  L3  _restore_on_exit (§5.2 live path, stubbed): all closes succeed
      -> closed_verified == closed, still_open == []; one close fails
      (stubbed _close_target False, tab still listed) -> the failed
      tab lands in still_open and NOT in closed_verified; a skip line
      with reason=before is logged for the baseline tab.
  L4  _sweep_orphans (§5.3): a legacy managed tab recorded in the
      registry is never closed by the sweep; a dead-owner orphan is.
  L5  _handle gate (D44 lock): lock module missing -> every driving
      tool is refused with 'd44 lock module missing' while
      browser_list_tabs still runs (read-only); a busy lock -> refused
      with 'browser busy' naming the holder; idle-held lock is
      released then re-acquired; a failed release still clears the
      held flag.
  L6  Real d44_browser_lock module (only when importable in this run —
      PYTHONPATH to d44/b3-lock-tests, or tools/ beside the MCP file):
      _d44_ensure_lock acquires a lock dir owned by "mcp" and
      _d44_release_lock removes it.

Run: python3 tests/test_ambient_136.py
"""
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

FIXES = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "mcp136", str(FIXES / "ambient-browser-mcp.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

DEAD_PID = "999991"  # never a live pid in the test run
MY_PID = str(os.getpid())


def _load_real_lock():
    """The real d44_browser_lock helper, if reachable in this run."""
    try:
        import d44_browser_lock
        return d44_browser_lock
    except ImportError:
        pass
    # H6 (R4-7): the module now lives in tools/; old candidates kept.
    for cand in (FIXES / "tools" / "d44_browser_lock.py",
                 FIXES / "d44_browser_lock.py"):
        if cand.is_file():
            break
    else:
        return None
    if cand.is_file():
        s2 = importlib.util.spec_from_file_location(
            "d44_browser_lock", str(cand))
        mod = importlib.util.module_from_spec(s2)
        s2.loader.exec_module(mod)
        return mod
    return None


REAL_LOCK = _load_real_lock()


class TestReconcileClosed136(unittest.TestCase):
    def test_all_closed(self):
        verified, still = m._reconcile_closed(
            {"a", "b"}, {"a": "https://example.com", "b": "https://example.org"},
            set(), {})
        self.assertEqual(verified, ["https://example.com", "https://example.org"])
        self.assertEqual(still, [])

    def test_one_still_open(self):
        verified, still = m._reconcile_closed(
            {"a", "b"}, {"a": "https://example.com", "b": "https://example.org"},
            {"b"}, {"b": {"id": "b", "url": "https://example.org"}})
        self.assertEqual(verified, ["https://example.com"])
        self.assertEqual(still, ["https://example.org"])

    def test_duplicate_url_twins(self):
        # Two tabs share one URL; only one closed -> the verified list
        # must carry the URL once, the still-open list once (by id,
        # never by URL — a URL match must not condemn the spared twin).
        verified, still = m._reconcile_closed(
            {"a", "b"}, {"a": "https://example.com", "b": "https://example.com"},
            {"b"}, {"b": {"id": "b", "url": "https://example.com"}})
        self.assertEqual(verified, ["https://example.com"])
        self.assertEqual(still, ["https://example.com"])


class TestSkipReason136(unittest.TestCase):
    def test_before(self):
        self.assertEqual(m._skip_reason(
            "t", "https://example.com", {"t"}, [], set(), set(),
            None, MY_PID, False, set()), "before")

    def test_keep_list(self):
        self.assertEqual(m._skip_reason(
            "t", "https://keep.example/x", set(), ["keep.example"],
            set(), set(), None, MY_PID, False, set()), "keep-list")

    def test_visible(self):
        self.assertEqual(m._skip_reason(
            "t", "https://example.com", set(), [], {"t"}, set(),
            None, MY_PID, False, set()), "visible")

    def test_live_other(self):
        self.assertEqual(m._skip_reason(
            "t", "https://example.com", set(), [], set(), {"t"},
            MY_PID, MY_PID, False, set()), "live-other")

    def test_own_not_clicked(self):
        self.assertEqual(m._skip_reason(
            "t", "https://example.com", set(), [], set(), set(),
            MY_PID, MY_PID, False, set()), "own-not-clicked")

    def test_candidate_returns_none(self):
        # Dead owner -> close candidate, not a skip.
        self.assertIsNone(m._skip_reason(
            "t", "https://example.com", set(), [], set(), set(),
            DEAD_PID, MY_PID, False, set()))
        # Own tab, clicked -> candidate.
        self.assertIsNone(m._skip_reason(
            "t", "https://example.com", set(), [], set(), set(),
            MY_PID, MY_PID, True, set()))


class TestRestoreOnExit136(unittest.TestCase):
    def _run(self, close_map):
        """close_map: tid -> bool the stubbed _close_target returns."""
        pages_before = [
            {"id": "t-base", "url": "chrome://newtab/", "title": "New Tab"},
            {"id": "t-own", "url": "https://example.com", "title": "Example"},
            {"id": "t-leak", "url": "https://example.org", "title": "Leak"},
        ]
        after_pages = [{"id": "t-base", "url": "chrome://newtab/",
                        "title": "New Tab"}]
        if not close_map.get("t-leak", True):
            after_pages.append({"id": "t-leak", "url": "https://example.org",
                                "title": "Leak"})
        calls = []

        def fake_list_pages():
            calls.append(1)
            # 1st call: pre-close list; later calls: post-close list.
            return list(pages_before) if len(calls) == 1 else list(after_pages)

        state = {"tabs": {}, "seen": {"t-leak": MY_PID},
                 "created": ["t-own", "t-leak"], "managed": None}
        saved = {}
        logs = []
        with mock.patch.object(m, "_list_pages", side_effect=fake_list_pages), \
             mock.patch.object(m, "_load_state", return_value=state), \
             mock.patch.object(m, "_save_state",
                               side_effect=lambda s: saved.update(s)), \
             mock.patch.object(m, "_state_lock"), \
             mock.patch.object(m, "_keep_patterns", return_value=[]), \
             mock.patch.object(m, "_visible_tab_ids", return_value=set()), \
             mock.patch.object(m, "_close_target",
                               side_effect=lambda tid: close_map.get(tid, True)), \
             mock.patch.object(m, "_target_openers", return_value=None), \
             mock.patch.object(m, "_load_hygiene",
                               return_value={"tabs_before": [
                                   {"id": "t-base"}]}), \
             mock.patch.object(m, "_save_hygiene"), \
             mock.patch.object(m, "_log", side_effect=logs.append):
            m._PROC["own_tab"] = "t-own"
            m._PROC["navigated"] = True
            m._PROC["clicked"] = True
            m._PROC["snapshot_taken"] = True
            m._PROC["tabs_before"] = ["t-base"]
            out = m._restore_on_exit()
        return out, logs

    def test_all_closed_verified(self):
        out, logs = self._run({"t-own": True, "t-leak": True})
        self.assertEqual(sorted(out["closed"]),
                         ["https://example.com", "https://example.org"])
        self.assertEqual(sorted(out["closed_verified"]),
                         ["https://example.com", "https://example.org"])
        self.assertEqual(out["still_open"], [])
        self.assertEqual(out["remaining"], ["chrome://newtab/"])
        self.assertEqual(out["remaining_count"], 1)
        self.assertTrue(any("reason=before" in l for l in logs),
                        f"no before skip line in: {logs}")

    def test_failed_close_lands_in_still_open(self):
        out, logs = self._run({"t-own": True, "t-leak": False})
        self.assertIn("https://example.com", out["closed_verified"])
        self.assertNotIn("https://example.org", out["closed_verified"])
        self.assertEqual(out["still_open"], ["https://example.org"])
        # The failed attempt is NOT in the bare claim either (no ACK)
        # — closed[] is ACKed closes, closed_verified[] is ACKed and
        # gone, still_open[] is attempted but present. That is the
        # point of §5.2: no list can contradict the re-list.
        self.assertEqual(out["closed"], ["https://example.com"])


class TestSweepLegacyManaged136(unittest.TestCase):
    def test_legacy_managed_never_swept(self):
        state = {"tabs": {}, "seen": {}, "created": ["t-mgr", "t-orphan"],
                 "managed": "t-mgr"}
        pages = [
            {"id": "t-mgr", "url": "https://example.com/managed",
             "title": "Managed"},
            {"id": "t-orphan", "url": "https://example.org", "title": "Orphan"},
        ]
        closed = []
        with mock.patch.object(m, "_list_pages", return_value=pages), \
             mock.patch.object(m, "_load_state", return_value=state), \
             mock.patch.object(m, "_load_hygiene",
                               return_value={"created_by_agent": []}), \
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


class FakeLock:
    """Stand-in for d44_browser_lock: scripted acquire/release."""

    def __init__(self, acquire_results):
        self.acquire_results = list(acquire_results)
        self.calls = []
        self.DEFAULT_LOCK_DIR = "/nonexistent-d44-test-lock"

    def acquire(self, owner, note="", lock_dir=None, wait_s=0, poll_s=5.0):
        self.calls.append(("acquire", owner, note, lock_dir, wait_s))
        return self.acquire_results.pop(0)

    def release(self, owner, lock_dir=None):
        self.calls.append(("release", owner, lock_dir))
        return True, {"holder": f"{owner} pid=1 2026-01-01T00:00:00Z x"}


class TestHandleGate136(unittest.TestCase):
    def setUp(self):
        self._saved_lock = m._D44_LOCK
        self._saved_wait = m.D44_LOCK_WAIT_S
        self._saved_held = m._PROC.get("lock_held")
        self._saved_last = m._PROC.get("lock_last_used")
        m._PROC["lock_held"] = False
        m._PROC["lock_last_used"] = 0.0

    def tearDown(self):
        m._D44_LOCK = self._saved_lock
        m.D44_LOCK_WAIT_S = self._saved_wait
        m._PROC["lock_held"] = self._saved_held
        m._PROC["lock_last_used"] = self._saved_last

    def _text(self, resp):
        content = (resp.get("result") or {}).get("content") or []
        return "".join(c.get("text", "") for c in content)

    def test_module_missing_refuses_driving_tools(self):
        m._D44_LOCK = None
        with mock.patch.object(m, "_log"):
            resp = m._handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": "browser_open",
                                         "arguments": {"url": "https://example.com"}}})
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("d44 lock module missing", self._text(resp))

    def test_module_missing_list_tabs_still_runs(self):
        m._D44_LOCK = None
        with mock.patch.object(m, "_log"), \
             mock.patch.object(m, "_list_pages", return_value=[]):
            m._PROC["own_tab"] = None
            resp = m._handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": "browser_list_tabs",
                                         "arguments": {}}})
        self.assertFalse(resp["result"]["isError"])
        self.assertNotIn("d44 lock module missing", self._text(resp))

    def test_busy_lock_refused_naming_holder(self):
        fake = FakeLock([(False, {"reason": "busy",
                                  "holder": "other pid=123 2026-12-03T07:00:00Z x",
                                  "age_s": 10.0, "stale": False})])
        m._D44_LOCK = fake
        m.D44_LOCK_WAIT_S = 0.5
        with mock.patch.object(m, "_log"):
            resp = m._handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": "browser_open",
                                         "arguments": {"url": "https://example.com"}}})
        self.assertTrue(resp["result"]["isError"])
        text = self._text(resp)
        self.assertIn("browser busy", text)
        self.assertIn("other pid=123", text)
        self.assertFalse(m._PROC["lock_held"])

    def test_acquire_then_gate_passes_and_flag_set(self):
        fake = FakeLock([(True, {"holder": "mcp pid=1 2026-01-01T00:00:00Z mcp-server",
                                 "age_s": 0.0, "stale": False, "takeover": False})])
        m._D44_LOCK = fake
        saved = m._HANDLERS["browser_open"]
        m._HANDLERS["browser_open"] = lambda args: {"ok": True, "marker": 1}
        try:
            with mock.patch.object(m, "_log"), \
                 mock.patch.object(m, "_note_current_url"):
                m._PROC["own_tab"] = None
                resp = m._handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": "browser_open",
                                             "arguments": {"url": "https://example.com"}}})
        finally:
            m._HANDLERS["browser_open"] = saved
        self.assertFalse(resp["result"]["isError"])
        self.assertTrue(m._PROC["lock_held"])
        self.assertEqual(fake.calls[0][0], "acquire")
        self.assertEqual(fake.calls[0][1], "mcp")

    def test_idle_lock_released_then_reacquired(self):
        fake = FakeLock([(True, {"holder": "mcp pid=1 2026-01-01T00:00:00Z mcp-server",
                                 "age_s": 0.0, "stale": False, "takeover": False})])
        m._D44_LOCK = fake
        m._PROC["lock_held"] = True
        m._PROC["lock_last_used"] = time.time() - 3600  # idle > 30 min
        with mock.patch.object(m, "_log"):
            ok, _info = m._d44_ensure_lock()
        self.assertTrue(ok)
        kinds = [c[0] for c in fake.calls]
        self.assertEqual(kinds, ["release", "acquire"])
        self.assertTrue(m._PROC["lock_held"])

    def test_failed_release_still_clears_flag(self):
        class FailingRelease(FakeLock):
            def release(self, owner, lock_dir=None):
                self.calls.append(("release", owner, lock_dir))
                return False, {"reason": "not_mine",
                               "holder": "other pid=9 2026-01-01T00:00:00Z x"}
        fake = FailingRelease([])
        m._D44_LOCK = fake
        m._PROC["lock_held"] = True
        with mock.patch.object(m, "_log"):
            m._d44_release_lock()
        self.assertFalse(m._PROC["lock_held"])


@unittest.skipUnless(REAL_LOCK is not None,
                     "real d44_browser_lock not importable in this run")
class TestRealLockModule136(unittest.TestCase):
    def test_ensure_acquires_and_release_removes(self):
        saved_lock = m._D44_LOCK
        m._D44_LOCK = REAL_LOCK
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = os.path.join(tmp, "d44-browser-lock")
            os.environ["D44_LOCK_DIR"] = lock_dir
            try:
                m._PROC["lock_held"] = False
                m._PROC["lock_last_used"] = 0.0
                with mock.patch.object(m, "_log"):
                    ok, info = m._d44_ensure_lock()
                self.assertTrue(ok, info)
                self.assertTrue(os.path.isdir(lock_dir))
                with open(os.path.join(lock_dir, "holder.txt")) as f:
                    self.assertTrue(f.read().startswith("mcp pid="))
                with mock.patch.object(m, "_log"):
                    m._d44_release_lock()
                self.assertFalse(os.path.isdir(lock_dir))
                self.assertFalse(m._PROC["lock_held"])
            finally:
                os.environ.pop("D44_LOCK_DIR", None)
                m._PROC["lock_held"] = False
                m._D44_LOCK = saved_lock


if __name__ == "__main__":
    unittest.main()
