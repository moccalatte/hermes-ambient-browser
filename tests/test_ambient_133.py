#!/usr/bin/env python3
"""Unit tests for ambient-browser MCP v1.3.3 (D43, CHECKLIST §9 item 4).

Covers, with a stubbed CDP layer (no Chrome, no network):
  F1  identical-submit dedup (browser_type + browser_human_type):
      same text + same page within 600 s -> refused; different text /
      different page / expired window / confirm_not_posted -> allowed;
      submit=false never deduped.
  F4  focus verification in browser_type: ambiguous fields refused with
      a candidate list; focus mismatch refused WITHOUT typing (no
      Input.insertText call); focus moving away between check and type
      refused; happy path types once with focus_ok=true.
  F2  browser_read_replies: scroll-step loop keeps loading while the
      page grows, stops after 2 dead rounds with exhausted=true;
      still-growing at the round budget -> more_remaining=true;
      nested-reply fallback no longer requires exactly one post URL
      per root (the old `urls.size === 1` rule is gone).
  M6  browser_click: visible + in-dialog match wins over a hidden
      background copy; all-hidden -> honest error; disabled-only ->
      disabled; dialog still open after click -> hint + coordinates
      for a human-click follow-up; locate/point traverse shadow DOM.

Run: python3 test_ambient_133.py
"""
import importlib.util
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

FIXES = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "mcp133", str(FIXES / "ambient-browser-mcp.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

TOKEN = "tokentoken"


class FakeCDP:
    """Dispatch _cdp_eval by distinctive JS substrings."""

    def __init__(self):
        self.calls = []          # (kind, expr) for _cdp_call
        self.eval_calls = []
        self.focus_mode = "ok"   # ok | mismatch | ambiguous | hidden-selector
        self.second_focus = TOKEN
        self.stamp_override = None   # set to force a focus-move-away
        self.url = "https://www.threads.net/@x/post/1"
        self.replies_seq = []    # list of _REPLIES_JS results, in order
        self.expand_seq = []     # list of _EXPAND_REPLIES_JS results
        self.heights = []        # scrollHeight values, in order
        self.click_cands = []    # _deep_collect descriptors
        self.dialog_open = False

    def eval(self, ws_url, expr, timeout=10.0):
        self.eval_calls.append(expr)
        if "return ae && ae.dataset" in expr:
            # second focus check in tool_browser_type (must come before
            # the field-JS branch: both mention mayoFocus/dataset).
            return self.second_focus
        if "ae.tagName" in expr and "activeElement" in expr:
            # browser_human_type focused-field read
            return {"tag": "TEXTAREA",
                    "placeholder": "Komentari sebagai Andre Milano"}
        if expr is m._REPLIES_JS or "POST_SEL" in expr and "push(" in expr:
            return self.replies_seq.pop(0) if self.replies_seq else {"items": []}
        if expr is m._EXPAND_REPLIES_JS or "remaining" in expr and "show more replies" in expr:
            return self.expand_seq.pop(0) if self.expand_seq else {"clicked": 0, "remaining": 0}
        if "mayoFocus" in expr:
            # The field JS stamps dataset.mayoFocus with a random token
            # (const token = "<hex>" in the JS); the second check must
            # return THAT token (else the tool correctly reports
            # "focus moved away").
            import re
            mm = re.search(r"const token = \"([0-9a-f]+)\"", expr)
            if mm:
                self.second_focus = self.stamp_override or mm.group(1)
            if self.focus_mode == "ambiguous":
                return {"ambiguous": True, "candidates": [
                    {"tag": "TEXTAREA", "type": "", "placeholder": "Komentari sebagai Andre Milano"},
                    {"tag": "DIV", "type": "", "placeholder": "Apa yang sedang terjadi?"}]}
            if self.focus_mode == "mismatch":
                return {"field": {"tag": "DIV", "type": "", "placeholder": "Composer"},
                        "focus_ok": False,
                        "active": {"tag": "TEXTAREA", "type": "", "placeholder": "Komentari sebagai Andre Milano"},
                        "candidates": 2}
            if self.focus_mode == "hidden-selector":
                return {"error": "selector matches a hidden/disabled/read-only field"}
            return {"field": {"tag": "DIV", "type": "", "placeholder": "Composer"},
                    "focus_ok": True, "active": None, "candidates": 1}
        if "scrollHeight" in expr:
            return self.heights.pop(0) if self.heights else 1000
        if "window.location.href" in expr:
            return self.url
        if "document.title" in expr:
            return "Threads"
        if "scrollIntoView" in expr:
            # the click-by-index eval inside _click_best_match
            return {"label": "Send without a note", "vx": 100, "vy": 200,
                    "sx": 700, "sy": 400, "in_dialog": True}
        if "in_dialog" in expr or "closest('[role=" in expr:
            return self.click_cands
        if "role=\"dialog\"" in expr:
            return self.dialog_open
        if "window.scrollBy" in expr:
            return None
        return None

    def call(self, ws_url, method, params=None, timeout=10.0):
        self.calls.append((method, params))
        return {}


class Base133(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mcp133-"))
        m.SUBMIT_LEDGER_FILE = self.tmp / "ledger.json"
        self.cdp = FakeCDP()
        self.patches = [
            mock.patch.object(m, "_cdp_eval", self.cdp.eval),
            mock.patch.object(m, "_cdp_call", self.cdp.call),
            mock.patch.object(m, "_tidy_tabs", lambda: 0),
            mock.patch.object(m, "_managed_tab",
                              lambda: {"webSocketDebuggerUrl": "ws://fake"}),
            mock.patch.object(m.time, "sleep", lambda s: None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()


class TestDedupF1(Base133):
    TEXT = "Semoga lancar ya buat putri kamu"

    def test_identical_submit_twice_second_refused(self):
        r1 = m.tool_browser_type({"text": self.TEXT, "submit": True})
        self.assertTrue(r1["ok"], r1)
        self.assertTrue(r1["submitted"])
        r2 = m.tool_browser_type({"text": self.TEXT, "submit": True})
        self.assertFalse(r2["ok"])
        self.assertIn("duplicate submit refused", r2["error"])
        self.assertIn("confirm_not_posted", r2["error"])

    def test_same_text_different_page_ok(self):
        m.tool_browser_type({"text": self.TEXT, "submit": True})
        self.cdp.url = "https://www.threads.net/@y/post/2"
        r = m.tool_browser_type({"text": self.TEXT, "submit": True})
        self.assertTrue(r["ok"], r)

    def test_different_text_same_page_ok(self):
        m.tool_browser_type({"text": self.TEXT, "submit": True})
        r = m.tool_browser_type({"text": "Teks yang sama sekali berbeda", "submit": True})
        self.assertTrue(r["ok"], r)

    def test_whitespace_variant_is_same_submit(self):
        m.tool_browser_type({"text": self.TEXT, "submit": True})
        r = m.tool_browser_type({"text": "  Semoga   lancar ya buat putri kamu  ",
                                 "submit": True})
        self.assertFalse(r["ok"])
        self.assertIn("duplicate submit refused", r["error"])

    def test_no_submit_never_deduped(self):
        for _ in range(2):
            r = m.tool_browser_type({"text": self.TEXT, "submit": False})
            self.assertTrue(r["ok"], r)

    def test_confirm_not_posted_overrides(self):
        m.tool_browser_type({"text": self.TEXT, "submit": True})
        r = m.tool_browser_type({"text": self.TEXT, "submit": True,
                                 "confirm_not_posted": True})
        self.assertTrue(r["ok"], r)

    def test_expired_window_passes(self):
        key = m._submit_key(self.cdp.url, self.TEXT)
        m._submit_ledger_save([{"key": key, "ts": time.time() - 700}])
        r = m.tool_browser_type({"text": self.TEXT, "submit": True})
        self.assertTrue(r["ok"], r)

    def test_ledger_bounded_and_corrupt_fails_open(self):
        m.SUBMIT_LEDGER_FILE.write_text("{not json")
        r = m.tool_browser_type({"text": self.TEXT, "submit": True})
        self.assertTrue(r["ok"], r)


class TestFocusF4(Base133):
    def test_ambiguous_fields_refused_with_candidates(self):
        self.cdp.focus_mode = "ambiguous"
        r = m.tool_browser_type({"text": "halo"})
        self.assertFalse(r["ok"])
        self.assertIn("ambiguous", r["error"])
        self.assertIn("Komentari sebagai Andre Milano", r["error"])
        self.assertIn("Apa yang sedang terjadi?", r["error"])
        self.assertEqual(self.cdp.calls, [], "must not type on ambiguity")

    def test_focus_mismatch_refuses_without_typing(self):
        self.cdp.focus_mode = "mismatch"
        r = m.tool_browser_type({"text": "halo", "selector": "div.composer"})
        self.assertFalse(r["ok"])
        self.assertIn("FOCUS MISMATCH", r["error"])
        self.assertEqual(self.cdp.calls, [])

    def test_focus_moves_away_refuses_without_typing(self):
        self.cdp.stamp_override = "other-token"
        r = m.tool_browser_type({"text": "halo"})
        self.assertFalse(r["ok"])
        self.assertIn("focus moved away", r["error"])
        self.assertEqual(self.cdp.calls, [])

    def test_hidden_selector_field_refused(self):
        self.cdp.focus_mode = "hidden-selector"
        r = m.tool_browser_type({"text": "halo", "selector": "#nope"})
        self.assertFalse(r["ok"])
        self.assertEqual(self.cdp.calls, [])

    def test_happy_path_types_once_with_focus_ok(self):
        r = m.tool_browser_type({"text": "halo"})
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["focus_ok"])
        self.assertEqual(r["field"]["placeholder"], "Composer")
        self.assertEqual([c[0] for c in self.cdp.calls], ["Input.insertText"])

    def test_human_type_hint_mismatch_refuses(self):
        with mock.patch.object(m, "_managed_url", lambda: self.cdp.url), \
             mock.patch.object(m, "_run_human") as run:
            r = m.tool_browser_human_type({"text": "halo", "field_hint": "Composer"})
            self.assertFalse(r["ok"])
            self.assertIn("FOCUS MISMATCH", r["error"])
            run.assert_not_called()


def _item(author, n):
    return {"author": author, "text": f"reply {n} " + "x" * 30,
            "time": "1h", "url": f"https://www.threads.net/@u/post/{n}",
            "main": False, "promoted": False}


class TestReadRepliesF2(Base133):
    def test_loads_all_then_exhausted(self):
        # Round 0: 2 items, page grows; step 2: 3rd item appears; then stable.
        self.cdp.replies_seq = [
            {"items": [_item("a", 1), _item("b", 2)]},
            {"items": [_item("a", 1), _item("b", 2)]},
            {"items": [_item("a", 1), _item("b", 2), _item("c", 3)]},
            {"items": [_item("a", 1), _item("b", 2), _item("c", 3)]},
            {"items": [_item("a", 1), _item("b", 2), _item("c", 3)]},
        ] * 4
        self.cdp.heights = [1000, 1500, 1500, 1500, 1500, 1500, 1500, 1500]
        self.cdp.expand_seq = [{"clicked": 1, "remaining": 0},
                               {"clicked": 0, "remaining": 0},
                               {"clicked": 0, "remaining": 0}]
        r = m.tool_browser_read_replies({"max_replies": 50, "expand_rounds": 3})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["total_found"], 3, r)
        self.assertEqual(r["returned"], 3)
        self.assertTrue(r["exhausted"], r)
        self.assertFalse(r["more_remaining"])
        self.assertGreater(r["scroll_steps"], 0)

    def test_still_growing_at_budget_reports_more_remaining(self):
        # Every extract adds 2 GENUINELY NEW items (distinct URLs) —
        # repeating the same items would be correctly deduped to 0 new.
        self.cdp.replies_seq = [
            {"items": [_item("a", i) for i in range(1, 2 * j + 1)]}
            for j in range(1, 33)
        ]
        self.cdp.heights = [1000 + 100 * i for i in range(40)]
        self.cdp.expand_seq = [{"clicked": 1, "remaining": 2}] * 6
        r = m.tool_browser_read_replies({"max_replies": 50, "expand_rounds": 3})
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["exhausted"])
        self.assertTrue(r["more_remaining"])
        self.assertEqual(r["expand_clicks"], 3)  # expand runs only rnd>0
        self.assertEqual(r["expand_buttons_remaining"], 2)

    def test_fallback_js_no_longer_requires_single_url_root(self):
        self.assertNotIn("urls.size === 1", m._REPLIES_JS)
        self.assertIn("roots.push(el)", m._REPLIES_JS)
        self.assertIn("SMALLEST", m._REPLIES_JS)
        self.assertIn("clicked", m._EXPAND_REPLIES_JS)
        self.assertIn("remaining", m._EXPAND_REPLIES_JS)


class TestModalClickM6(Base133):
    def _cands(self):
        return [
            {"i": 0, "tag": "BUTTON", "hay": "send without a note",
             "label": "Send without a note", "disabled": False,
             "visible": False, "in_dialog": False, "x": 10, "y": 10},
            {"i": 1, "tag": "BUTTON", "hay": "send without a note",
             "label": "Send without a note", "disabled": False,
             "visible": True, "in_dialog": True, "x": 100, "y": 200},
        ]

    def test_dialog_match_beats_hidden_background_copy(self):
        self.cdp.click_cands = self._cands()
        self.cdp.dialog_open = False
        r = m.tool_browser_click({"text": "Send without a note"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["x"], 700)   # screen coords from the click eval
        self.assertTrue(r["in_dialog"])
        self.assertEqual(r["candidates"], 2)

    def test_dialog_still_open_reports_hint(self):
        self.cdp.click_cands = self._cands()
        self.cdp.dialog_open = True
        r = m.tool_browser_click({"text": "Send without a note"})
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["dialog_still_open"])
        self.assertIn("STILL open", r["hint"])
        self.assertEqual(r["x"], 700)

    def test_all_hidden_is_honest_error(self):
        cands = self._cands()
        cands[1]["visible"] = False
        self.cdp.click_cands = cands
        r = m.tool_browser_click({"text": "Send without a note"})
        self.assertFalse(r["ok"])
        self.assertIn("not visible", r["error"])

    def test_disabled_only_is_disabled(self):
        cands = self._cands()
        for c in cands:
            c["disabled"] = True
            c["visible"] = True
        self.cdp.click_cands = cands
        r = m.tool_browser_click({"text": "Send without a note"})
        self.assertFalse(r["ok"])
        self.assertIn("disabled", r["error"])

    def test_locate_js_traverses_shadow_dom(self):
        import inspect
        self.assertIn("queryDeep", m._LOCATE_JS)
        self.assertIn("shadowRoot", m._LOCATE_JS)
        self.assertIn("shadowRoot", inspect.getsource(m._deep_collect))
        self.assertIn("shadowRoot", inspect.getsource(m._click_best_match))


if __name__ == "__main__":
    unittest.main()
