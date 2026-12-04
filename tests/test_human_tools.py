#!/usr/bin/env python3
"""Unit tests for ambient-browser MCP v1.3.0 (D36 human-input rung).

Mocked: no Chrome, no CDP, no xdotool, no ffmpeg. Stdlib unittest only:
    python3 -m unittest tests.test_human_tools -v
from ~/workspace/ambient-browser/.
"""
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SERVER = Path(__file__).resolve().parent.parent / "ambient-browser-mcp.py"


def load_server(tmp):
    spec = importlib.util.spec_from_file_location("ambient_mcp_v12", SERVER)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ambient_mcp_v12"] = mod
    spec.loader.exec_module(mod)
    # Redirect all on-disk state to tmp so tests never touch ~/.local/share.
    mod.BASE = Path(tmp)
    mod.LOG = Path(tmp) / "m.log"
    mod.STATE_FILE = Path(tmp) / "tab.json"
    mod.HYGIENE_FILE = Path(tmp) / "hyg.json"
    mod.HUMAN_LEDGER = Path(tmp) / "human.jsonl"
    mod.SCREENSHOT_DIR = Path(tmp) / "shots"
    mod._HUMAN_CALLS.clear()
    mod._HUMAN_FAILS.clear()
    return mod


class _FakeRun:
    def __init__(self, seen):
        self.seen = seen

    def __call__(self, cmd, **kw):
        self.seen.append(cmd)

        class R:
            returncode = 0
            stdout = "planned ok\n"
            stderr = ""
        return R()


class HumanToolsTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.mod = load_server(str(self.tmp))
        self._saved = {}

    def tearDown(self):
        for name, val in self._saved.items():
            setattr(self.mod, name, val)
        self._td.cleanup()

    def patch(self, name, val):
        if name not in self._saved:
            self._saved[name] = getattr(self.mod, name)
        setattr(self.mod, name, val)

    def no_cdp(self):
        def boom(*a, **k):
            raise AssertionError("CDP touched unexpectedly")
        self.patch("_managed_tab", boom)
        self.patch("_cdp_eval", boom)
        self.patch("_tidy_tabs", boom)

    # ------------------------------------------------------------- blocklist
    def test_blocked_nav_dm_urls(self):
        for url in (
            "https://x.com/messages",
            "https://twitter.com/messages/123",
            "https://www.facebook.com/messages/t/1",
            "https://www.instagram.com/direct/inbox/",
            "https://www.linkedin.com/messaging/",
            "https://www.reddit.com/message/compose/",
            "https://www.threads.com/t/abc/messages",
        ):
            with self.subTest(url=url):
                self.assertIsNotNone(self.mod._blocked_nav_reason(url))

    def test_blocked_nav_allows_normal_urls(self):
        for url in (
            "https://x.com/home",
            "https://www.threads.net/@user/post/123",
            "https://www.facebook.com/",
            "https://www.linkedin.com/feed/",
            "https://www.reddit.com/r/python/",
            "https://www.instagram.com/",
        ):
            with self.subTest(url=url):
                self.assertIsNone(self.mod._blocked_nav_reason(url))

    def test_browser_open_refuses_dm_before_cdp(self):
        self.no_cdp()
        out = self.mod.tool_browser_open({"url": "https://x.com/messages"})
        self.assertFalse(out["ok"])
        self.assertIn("DM", out["error"])

    def test_browser_click_post_refuses_dm_target(self):
        self.patch("_tidy_tabs", lambda: 0)
        self.patch("_managed_tab", lambda: {"webSocketDebuggerUrl": "ws://x"})
        self.patch("_cdp_eval", lambda *a, **k: ["https://x.com/messages/123"])
        out = self.mod.tool_browser_click_post({"index": 0})
        self.assertFalse(out["ok"])
        self.assertIn("DM", out["error"])

    # ------------------------------------------------------------- browser_point
    def test_browser_point_applies_window_offset(self):
        self.patch("_managed_tab", lambda: {"webSocketDebuggerUrl": "ws://x"})

        def fake_eval(ws, expr, timeout=10.0):
            if "querySelector" in expr:
                # JS returns the CENTRE of the first client rect, not the raw rect
                return {"x": 100, "y": 200, "width": 20, "height": 20,
                        "visible": True, "label": "Notifications"}
            return {"sx": 560, "sy": 42, "ow": 945, "iw": 945,
                    "oh": 1033, "ih": 890}
        self.patch("_cdp_eval", fake_eval)
        out = self.mod.tool_browser_point({"selector": "button[aria-label='X']"})
        # centre (100, 200) + offset x +560, y +185 (42 + 1033-890)
        self.assertEqual(out, {"ok": True, "x": 660, "y": 385,
                               "label": "Notifications",
                               "selector": "button[aria-label='X']"})

    def test_browser_point_not_found(self):
        self.patch("_managed_tab", lambda: {"webSocketDebuggerUrl": "ws://x"})
        self.patch("_cdp_eval", lambda *a, **k: None)
        self.assertFalse(
            self.mod.tool_browser_point({"selector": ".nope"})["ok"])

    def test_browser_point_outside_viewport(self):
        self.patch("_managed_tab", lambda: {"webSocketDebuggerUrl": "ws://x"})
        self.patch("_cdp_eval", lambda *a, **k: {"x": 0, "y": 5000,
                                                 "width": 10, "height": 10,
                                                 "visible": False, "label": ""})
        out = self.mod.tool_browser_point({"selector": "div"})
        self.assertFalse(out["ok"])
        self.assertIn("viewport", out["error"])

    # ------------------------------------------------------------- human tools
    def _mock_human_ok(self, seen):
        self._saved_run = subprocess.run
        subprocess.run = _FakeRun(seen)
        self.addCleanup(lambda: setattr(subprocess, "run", self._saved_run))

    def test_human_click_dry_run_uses_selector_point(self):
        self.patch("_tidy_tabs", lambda: 0)
        self.patch("_managed_tab", lambda: {"webSocketDebuggerUrl": "ws://x"})
        self.patch("_managed_url", lambda: "https://x.com/home")

        def fake_eval(ws, expr, timeout=10.0):
            if "querySelector" in expr:
                # JS returns the CENTRE of the first client rect
                return {"x": 105, "y": 205, "width": 10, "height": 10,
                        "visible": True, "label": "btn"}
            return {"sx": 0, "sy": 0, "ow": 100, "iw": 100,
                    "oh": 100, "ih": 100}
        self.patch("_cdp_eval", fake_eval)
        seen = []
        self._mock_human_ok(seen)
        out = self.mod.tool_browser_human_click({"selector": "button",
                                                 "dry_run": True})
        self.assertTrue(out["ok"])
        self.assertEqual((out["x"], out["y"]), (105, 205))
        # --dry-run is a TOP-LEVEL flag: it must sit right after the script,
        # before the subcommand. ("move ... --dry-run" is NOT parsed and
        # would attempt a real move — caught live 2026-12-03.)
        self.assertEqual(seen[0][2], "--dry-run")
        self.assertIn("--click", seen[0])
        lines = (self.tmp / "human.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["tool"], "browser_human_click")

    def test_human_click_selector_outside_viewport_refused(self):
        # Ronde 6 R6-6 §5.4: selector di luar viewport DITOLAK, sama
        # seperti browser_point (bukan diklik buta — FB4 10:15:53).
        self.patch("_tidy_tabs", lambda: 0)
        self.patch("_managed_tab", lambda: {"webSocketDebuggerUrl": "ws://x"})
        self.patch("_managed_url", lambda: "https://x.com/home")
        self.patch("_cdp_eval", lambda *a, **k: {"x": 0, "y": 5000,
                                                 "width": 10, "height": 10,
                                                 "visible": False, "label": ""})
        out = self.mod.tool_browser_human_click({"selector": "div"})
        self.assertFalse(out["ok"])
        self.assertIn("viewport", out["error"])

    def test_human_click_rejects_invented_coords(self):
        self.patch("_tidy_tabs", lambda: 0)
        self.patch("_managed_url", lambda: "https://x.com/home")
        self.patch("_screen_size", lambda: (1920, 1080))
        out = self.mod.tool_browser_human_click({"x": 99999, "y": 5})
        self.assertFalse(out["ok"])
        self.assertIn("outside the screen", out["error"])

    def test_human_click_needs_selector_or_xy(self):
        self.patch("_tidy_tabs", lambda: 0)
        self.patch("_managed_url", lambda: "https://x.com/home")
        self.assertFalse(self.mod.tool_browser_human_click({})["ok"])

    def test_human_scroll_dry_run(self):
        self.patch("_managed_url", lambda: "https://x.com/home")
        seen = []
        self._mock_human_ok(seen)
        out = self.mod.tool_browser_human_scroll(
            {"direction": "down", "n": 2, "dry_run": True})
        self.assertTrue(out["ok"])
        self.assertEqual(out["n"], 2)
        self.assertEqual(seen[0][2:], ["--dry-run", "scroll", "down", "2"])

    def test_human_input_real_script_dry_run(self):
        """The REAL human_input.py (kanonik H1, serumah dengan MCP):
        --dry-run scroll/type plan without moving anything or needing
        xdotool / a display. Guards the flag-order fix above."""
        script = (Path(__file__).resolve().parent.parent
                  / "human_input.py")
        if not script.exists():
            self.skipTest("human-input repo not present")
        for argv in (["--dry-run", "scroll", "down", "3"],
                     ["--dry-run", "type", "hello"]):
            proc = subprocess.run([sys.executable, str(script)] + argv,
                                  capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("[dry-run]", proc.stdout)

    def test_human_scroll_bad_direction(self):
        out = self.mod.tool_browser_human_scroll({"direction": "sideways"})
        self.assertFalse(out["ok"])

    def test_human_type_too_long(self):
        out = self.mod.tool_browser_human_type({"text": "x" * 2001})
        self.assertFalse(out["ok"])
        self.assertIn("2000", out["error"])

    def test_browser_key_allowlist(self):
        out = self.mod.tool_browser_key({"key": "ctrl+alt+Delete"})
        self.assertFalse(out["ok"])
        self.assertIn("allowed key set", out["error"])
        out = self.mod.tool_browser_key({"key": "Escape", "dry_run": True})
        self.assertTrue(out["ok"])
        self.assertEqual(out["key"], "Escape")

    # ------------------------------------------------------------- guards
    def test_rate_limit_blocks_31st_action(self):
        import time as _t
        self.mod._HUMAN_CALLS.extend([_t.time()] * 30)
        self.patch("_managed_url", lambda: "https://x.com/home")
        out = self.mod.tool_browser_human_scroll({"direction": "down",
                                                  "dry_run": True})
        self.assertFalse(out["ok"])
        self.assertIn("rate limit", out["error"])

    def test_breaker_blocks_identical_failure(self):
        self.patch("_tidy_tabs", lambda: 0)
        self.patch("_managed_url", lambda: "https://x.com/home")
        self.patch("_screen_size", lambda: (1920, 1080))
        args = {"x": 99999, "y": 5}
        for _ in range(3):
            out = self.mod.tool_browser_human_click(args)
            self.assertFalse(out["ok"])
            self.assertIn("outside the screen", out["error"])
        out = self.mod.tool_browser_human_click(args)
        self.assertFalse(out["ok"])
        self.assertIn("circuit breaker", out["error"])

    def test_screenshot_dry_run(self):
        out = self.mod.tool_browser_screenshot({"dry_run": True})
        self.assertTrue(out["ok"])
        self.assertTrue(out["dry_run"])
        self.assertTrue(out["path"].endswith(".png"))

    def test_tools_list_has_new_tools_and_version(self):
        self.assertEqual(self.mod.VERSION, "1.4.2")
        names = [t[0] for t in self.mod.TOOLS]
        for want in ("browser_point", "browser_screenshot",
                     "browser_human_click", "browser_human_scroll",
                     "browser_human_type", "browser_key"):
            self.assertIn(want, names)
        self.assertEqual(len(names), len(set(names)))
        resp = self.mod._handle({"method": "initialize", "id": 1,
                                 "params": {"protocolVersion": "2024-11-05"}})
        self.assertEqual(resp["result"]["serverInfo"]["version"], "1.4.2")
        listed = self.mod._handle({"method": "tools/list", "id": 2})
        listed_names = [t["name"] for t in listed["result"]["tools"]]
        self.assertIn("browser_human_click", listed_names)


if __name__ == "__main__":
    unittest.main()
