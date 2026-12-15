#!/usr/bin/env python3
"""Unit tests: browser-lock fail-fast (MCP 1.5.2, mandate 2026-12-15).

Incident: a fresh webapp session burned 2x120 s on 'browser busy'
because acquire waited the full 120 s before refusing, and the
30 min idle rule let a leftover MCP server block new sessions.
The holder timestamp (UTC) was also misread as local time.

  F1  Busy fails fast: fresh-heartbeat holder -> acquire with the MCP
      defaults refuses in ~D44_LOCK_WAIT_S (<=5 s), not 120 s.
  F2  Idle MCP holder (heartbeat older than idle_stale_s) is taken
      over immediately.
  F3  Actively-driving holder is never stolen: fresh heartbeat, and
      touch() during a long call keeps it fresh past the idle window.
  F4  describe_holder renders claim time in local time + heartbeat age.
  F5  _handle busy refusal end-to-end (real lock module): fast, names
      holder with local time.
  F6  Stolen lock detected: lock_held flag set but holder.txt now
      names another pid -> next ensure re-acquires (and busy-refuses
      against the fresh holder) instead of driving unlocked.

Run:  python3 tests/test_lock_failfast_152.py
"""
import importlib.util
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m = _load("amb152", os.path.join(HERE, "..", "ambient-browser-mcp.py"))
d44 = _load("d44_152", os.path.join(HERE, "..", "tools", "d44_browser_lock.py"))


def _holder(lock_dir, owner="mcp", pid=None, age_s=0):
    os.makedirs(lock_dir, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    path = os.path.join(lock_dir, "holder.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"{owner} pid={pid or os.getpid()} {ts} mcp-server\n")
    if age_s:
        old = time.time() - age_s
        os.utime(path, (old, old))
    return path


class TestLockFailFast152(unittest.TestCase):
    def test_defaults_fail_fast_and_short_idle(self):
        self.assertLessEqual(m.D44_LOCK_WAIT_S, 5)
        self.assertLessEqual(m.D44_LOCK_IDLE_S, 300)
        self.assertEqual(d44.IDLE_STALE_S, 180)

    def test_busy_refuses_fast(self):  # F1
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = os.path.join(tmp, "lock")
            _holder(lock_dir)  # live pid, fresh heartbeat
            t0 = time.time()
            ok, info = d44.acquire(
                "mcp", lock_dir=lock_dir, wait_s=m.D44_LOCK_WAIT_S,
                poll_s=0.5, idle_stale_s=m.D44_LOCK_IDLE_S)
            elapsed = time.time() - t0
            self.assertFalse(ok)
            self.assertEqual(info["reason"], "busy")
            self.assertLess(elapsed, 7, f"busy took {elapsed:.1f}s")

    def test_idle_holder_taken_over(self):  # F2
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = os.path.join(tmp, "lock")
            _holder(lock_dir, age_s=d44.IDLE_STALE_S + 60)
            t0 = time.time()
            ok, info = d44.acquire(
                "mcp", lock_dir=lock_dir, wait_s=m.D44_LOCK_WAIT_S,
                poll_s=0.5, idle_stale_s=m.D44_LOCK_IDLE_S)
            self.assertTrue(ok, info)
            self.assertTrue(info["takeover"])
            self.assertLess(time.time() - t0, 2)

    def test_active_holder_never_stolen(self):  # F3
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = os.path.join(tmp, "lock")
            path = _holder(lock_dir, age_s=d44.IDLE_STALE_S + 60)
            # Heartbeat during a long call refreshes mtime -> not stale.
            self.assertTrue(d44.touch("mcp", lock_dir=lock_dir,
                                      expect_pid=os.getpid()))
            self.assertFalse(d44.is_stale(lock_dir))
            ok, info = d44.acquire(
                "mcp", lock_dir=lock_dir, wait_s=0,
                idle_stale_s=m.D44_LOCK_IDLE_S)
            self.assertFalse(ok)
            self.assertEqual(info["reason"], "busy")
            # Non-MCP holder: never yanked however old the heartbeat.
            _holder(lock_dir, owner="builder", age_s=99999)
            self.assertFalse(d44.is_stale(lock_dir))
            self.assertTrue(os.path.isfile(path))

    def test_describe_holder_local_time(self):  # F4
        holder = "mcp pid=3304886 2026-12-15T05:03:21Z mcp-server"
        desc = d44.describe_holder(holder, age_s=95)
        self.assertIn("mcp pid=3304886", desc)
        local = datetime(2026, 12, 15, 5, 3, 21,
                         tzinfo=timezone.utc).astimezone()
        self.assertIn(local.strftime("%H:%M:%S %Z"), desc)
        self.assertIn("last activity 95s ago", desc)
        self.assertEqual(d44.describe_holder(None), "unknown holder")


class TestHandleBusy152(unittest.TestCase):
    def setUp(self):
        self._saved = (m._D44_LOCK, m._PROC.get("lock_held"),
                       m._PROC.get("lock_last_used"),
                       os.environ.get("D44_LOCK_DIR"))
        m._D44_LOCK = d44
        m._PROC["lock_held"] = False
        m._PROC["lock_last_used"] = 0.0

    def tearDown(self):
        (m._D44_LOCK, m._PROC["lock_held"], m._PROC["lock_last_used"],
         saved_dir) = self._saved
        if saved_dir is None:
            os.environ.pop("D44_LOCK_DIR", None)
        else:
            os.environ["D44_LOCK_DIR"] = saved_dir

    def _call_open(self):
        with mock.patch.object(m, "_log"):
            return m._handle({"jsonrpc": "2.0", "id": 1,
                              "method": "tools/call",
                              "params": {"name": "browser_open",
                                         "arguments": {
                                             "url": "https://example.com"}}})

    def _text(self, resp):
        content = (resp.get("result") or {}).get("content") or []
        return "".join(c.get("text", "") for c in content)

    def test_handle_busy_fast_with_local_time(self):  # F5
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = os.path.join(tmp, "lock")
            # Other owner token, live pid, fresh heartbeat: never stale.
            _holder(lock_dir, owner="other")
            os.environ["D44_LOCK_DIR"] = lock_dir
            t0 = time.time()
            resp = self._call_open()
            elapsed = time.time() - t0
            self.assertTrue(resp["result"]["isError"])
            text = self._text(resp)
            self.assertIn("browser busy", text)
            self.assertIn("local time", text)
            self.assertIn("last activity", text)
            self.assertLess(elapsed, 7, f"busy refusal took {elapsed:.1f}s")
            self.assertFalse(m._PROC["lock_held"])

    def test_stolen_lock_detected(self):  # F6
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = os.path.join(tmp, "lock")
            os.environ["D44_LOCK_DIR"] = lock_dir
            with mock.patch.object(m, "_log"):
                ok, _ = m._d44_ensure_lock()
            self.assertTrue(ok)
            self.assertTrue(m._PROC["lock_held"])
            # Another driver took over while we were idle.
            _holder(lock_dir, owner="other", pid=os.getppid())
            m._PROC["lock_last_used"] = time.time()  # not idle ourselves
            with mock.patch.object(m, "_log"):
                ok, info = m._d44_ensure_lock()
            self.assertFalse(ok, "must not drive on a stolen lock")
            self.assertEqual(info["reason"], "busy")
            self.assertFalse(m._PROC["lock_held"])


if __name__ == "__main__":
    unittest.main()
