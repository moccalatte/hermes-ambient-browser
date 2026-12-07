#!/usr/bin/env python3
"""Unit tests for ambient-browser MCP v1.4.3 (Ronde 6 R6-6 §5.5 —
browser_cdp_click: trusted CDP Input.dispatchMouseEvent at viewport
coordinates, proven live by R3-1: X caret menu + Threads ... menu
open first try, X 2/2 hidden, Threads 1/1 hidden).

Covers, with a stubbed CDP layer (no Chrome, no network):
  (a) _cdp_click_at: exact R3-1 event sequence per click
      (mouseMoved -> mousePressed -> mouseReleased, button left,
      clickCount increments per repeat), 3 events per click;
  (b) tool_browser_cdp_click validation: missing coordinates fail,
      x/y ARGUMENT NAMES are refused (fail-closed — the tool only
      accepts viewport_x/viewport_y; in-bounds screen-coordinate
      VALUES passed as viewport_x/viewport_y are ACCEPTED and click
      the wrong point — M3, R6-6, the server cannot tell screen
      from viewport values), non-integer coords fail,
      out-of-viewport coords fail, clicks clamps to
      1..3, dry_run dispatches nothing;
  (c) tool_browser_cdp_click success: echoes viewport coords +
      clicks + url, sets _PROC["clicked"], CDP error reported
      honestly with the tool prefix;
  (d) registration: browser_cdp_click in TOOLS/_HANDLERS with
      viewport_x/viewport_y required, description names
      dispatchMouseEvent + viewport.

Run: python3 tests/test_cdp_click_141.py
"""
import importlib.util
import time
import unittest
from pathlib import Path

FIXES = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "mcp141", str(FIXES / "ambient-browser-mcp.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

WS = "ws://127.0.0.1:9222/x"
VIEW_W, VIEW_H = 1920, 1053


class CdpClickTestBase(unittest.TestCase):
    def setUp(self):
        self.calls = []  # (method, params) per _cdp_call
        self._real = {}
        for name in ("_log", "_tidy_tabs", "_managed_tab",
                     "_cdp_call", "_cdp_eval"):
            self._real[name] = getattr(m, name)
        m._log = lambda msg: None  # silence: no live log writes
        m._tidy_tabs = lambda: 0
        m._managed_tab = lambda: {"id": "tab1",
                                  "webSocketDebuggerUrl": WS}
        m._cdp_call = self._fake_cdp_call
        m._cdp_eval = self._fake_cdp_eval
        self._real_sleep = time.sleep
        time.sleep = lambda s: None
        m._PROC["clicked"] = False
        self.fail_call = False

    def tearDown(self):
        for name, fn in self._real.items():
            setattr(m, name, fn)
        time.sleep = self._real_sleep

    def _fake_cdp_call(self, ws_url, method, params=None, timeout=15.0):
        if self.fail_call:
            raise RuntimeError("CDP Input.dispatchMouseEvent error: "
                               "{'code': -32000, 'message': 'boom'}")
        self.calls.append((method, params or {}))
        return {}

    def _fake_cdp_eval(self, ws_url, expression, timeout=15.0):
        if "innerWidth" in expression:
            return VIEW_W
        if "innerHeight" in expression:
            return VIEW_H
        if "location.href" in expression:
            return "https://x.com/home"
        return None

    def dispatch_calls(self):
        return [p for meth, p in self.calls
                if meth == "Input.dispatchMouseEvent"]


class TestCdpClickAt(CdpClickTestBase):
    def test_one_click_three_events_r31_sequence(self):
        m._cdp_click_at(WS, 1141, 469, 1)
        evs = self.dispatch_calls()
        self.assertEqual(len(evs), 3)
        self.assertEqual([e["type"] for e in evs],
                         ["mouseMoved", "mousePressed", "mouseReleased"])
        for e in evs:
            self.assertEqual((e["x"], e["y"]), (1141, 469))
        # R3-1: mouseMoved carries no button; press/release are left.
        self.assertNotIn("button", evs[0])
        self.assertEqual(evs[1]["button"], "left")
        self.assertEqual(evs[2]["button"], "left")
        self.assertEqual(evs[1]["clickCount"], 1)
        self.assertEqual(evs[2]["clickCount"], 1)

    def test_two_clicks_clickcount_increments(self):
        m._cdp_click_at(WS, 100, 200, 2)
        evs = self.dispatch_calls()
        self.assertEqual(len(evs), 6)
        self.assertEqual([e["type"] for e in evs],
                         ["mouseMoved", "mousePressed", "mouseReleased"] * 2)
        self.assertEqual([e.get("clickCount") for e in evs],
                         [None, 1, 1, None, 2, 2])

    def test_three_clicks_nine_events(self):
        m._cdp_click_at(WS, 50, 60, 3)
        self.assertEqual(len(self.dispatch_calls()), 9)

    def test_cdp_error_propagates(self):
        self.fail_call = True
        with self.assertRaises(RuntimeError):
            m._cdp_click_at(WS, 100, 200, 1)


class TestToolValidation(CdpClickTestBase):
    def test_missing_coordinates_fails(self):
        out = m.tool_browser_cdp_click({})
        self.assertFalse(out["ok"])
        self.assertIn("viewport_x", out["error"])

    def test_xy_arg_names_refused_fail_closed(self):
        # browser_locate's plain x/y are SCREEN coordinates — but what
        # is refused here is the ARGUMENT NAMES x/y (the tool only
        # accepts viewport_x/viewport_y). In-bounds screen VALUES
        # passed AS viewport_x/viewport_y are accepted (M3, R6-6) —
        # see test_screen_values_as_viewport_are_accepted.
        out = m.tool_browser_cdp_click({"x": 1141, "y": 469})
        self.assertFalse(out["ok"])
        self.assertIn("SCREEN", out["error"])

    def test_screen_values_as_viewport_are_accepted(self):
        # M3 (R6-6, Ronde 6): the server CANNOT tell screen from
        # viewport values — it only bounds-checks numbers. In-bounds
        # screen coordinates passed as viewport_x/viewport_y dispatch
        # (and click the wrong point). The ONLY defense is the agent
        # passing viewport values — hence the registry warning.
        out = m.tool_browser_cdp_click({"viewport_x": 1141,
                                        "viewport_y": 469})
        self.assertTrue(out["ok"])
        self.assertEqual(len(self.dispatch_calls()), 3)

    def test_non_integer_coordinates_fail(self):
        out = m.tool_browser_cdp_click(
            {"viewport_x": "kiri", "viewport_y": 100})
        self.assertFalse(out["ok"])
        self.assertIn("integers", out["error"])

    def test_out_of_viewport_fails(self):
        out = m.tool_browser_cdp_click(
            {"viewport_x": 1920, "viewport_y": 100})
        self.assertFalse(out["ok"])
        self.assertIn("outside the viewport", out["error"])
        self.assertEqual(self.dispatch_calls(), [])
        out = m.tool_browser_cdp_click(
            {"viewport_x": 100, "viewport_y": -5})
        self.assertFalse(out["ok"])

    def test_clicks_zero_clamps_to_one(self):
        out = m.tool_browser_cdp_click(
            {"viewport_x": 1141, "viewport_y": 469, "clicks": 0})
        self.assertTrue(out["ok"])
        self.assertEqual(out["clicks"], 1)
        self.assertEqual(len(self.dispatch_calls()), 3)

    def test_clicks_nine_clamps_to_three(self):
        out = m.tool_browser_cdp_click(
            {"viewport_x": 1141, "viewport_y": 469, "clicks": 9})
        self.assertTrue(out["ok"])
        self.assertEqual(out["clicks"], 3)
        self.assertEqual(len(self.dispatch_calls()), 9)

    def test_non_integer_clicks_fails(self):
        out = m.tool_browser_cdp_click(
            {"viewport_x": 100, "viewport_y": 100, "clicks": "dua"})
        self.assertFalse(out["ok"])
        self.assertIn("clicks", out["error"])

    def test_dry_run_dispatches_nothing(self):
        out = m.tool_browser_cdp_click(
            {"viewport_x": 1141, "viewport_y": 469, "dry_run": True})
        self.assertTrue(out["ok"])
        self.assertTrue(out["dry_run"])
        self.assertEqual(self.dispatch_calls(), [])
        self.assertFalse(m._PROC["clicked"])


class TestToolSuccess(CdpClickTestBase):
    def test_success_echoes_coords_clicks_url(self):
        out = m.tool_browser_cdp_click(
            {"viewport_x": 1141, "viewport_y": 469})
        self.assertTrue(out["ok"])
        self.assertEqual(out["viewport_x"], 1141)
        self.assertEqual(out["viewport_y"], 469)
        self.assertEqual(out["clicks"], 1)
        self.assertEqual(out["url"], "https://x.com/home")
        self.assertEqual(len(self.dispatch_calls()), 3)

    def test_success_marks_clicked(self):
        # A click can open a new tab (target=_blank): the tidy/exit
        # paths must know a click happened.
        m.tool_browser_cdp_click({"viewport_x": 100, "viewport_y": 100})
        self.assertTrue(m._PROC["clicked"])

    def test_cdp_error_reported_honestly(self):
        self.fail_call = True
        out = m.tool_browser_cdp_click(
            {"viewport_x": 100, "viewport_y": 100})
        self.assertFalse(out["ok"])
        self.assertTrue(out["error"].startswith("browser_cdp_click"))


class TestRegistration(unittest.TestCase):
    def test_in_handlers(self):
        self.assertIn("browser_cdp_click", m._HANDLERS)
        self.assertIs(m._HANDLERS["browser_cdp_click"],
                      m.tool_browser_cdp_click)

    def test_tools_entry_schema(self):
        entry = next(t for t in m.TOOLS if t[0] == "browser_cdp_click")
        _, _, schema, desc = entry
        self.assertEqual(sorted(schema["required"]),
                         ["viewport_x", "viewport_y"])
        self.assertIn("viewport_x", schema["properties"])
        self.assertIn("viewport_y", schema["properties"])
        self.assertIn("clicks", schema["properties"])
        self.assertIn("Input.dispatchMouseEvent", desc)
        self.assertIn("viewport", desc.lower())

    def test_tools_list_names_it(self):
        out = m._handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = [t["name"] for t in out["result"]["tools"]]
        self.assertIn("browser_cdp_click", names)

    def test_version_is_142(self):
        self.assertEqual(m.VERSION, "1.4.4")


if __name__ == "__main__":
    unittest.main(verbosity=2)
