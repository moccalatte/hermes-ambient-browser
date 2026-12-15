#!/usr/bin/env python3
"""Unit tests for LinkedIn support v1.5.0 — no Chrome needed.

Covers: D40 click guard (pure), safe_collect LinkedIn merge (stubbed
CDP), login classification with SDUI contentCards, version.

Run: python3 tests/test_linkedin_150.py
"""
import importlib.util
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "amb", os.path.join(HERE, "..", "ambient-browser-mcp.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
time.sleep = lambda s: None
m._tidy_tabs = lambda: 0
m._managed_tab = lambda: {"id": "tab1",
                          "webSocketDebuggerUrl": "ws://127.0.0.1:9222/x"}
m._note_current_url = lambda: None

LI = "https://www.linkedin.com/feed/"


class GuardTest(unittest.TestCase):
    def test_version(self):
        self.assertEqual(m.VERSION, "1.5.2")

    def test_connect_blocked(self):
        for label in ("Invite Budi to connect", "Connect",
                      "Send without a note", "Add connection"):
            self.assertIsNotNone(
                m._linkedin_click_block_reason(LI, label), label)

    def test_write_actions_blocked(self):
        for label in ("Comment", "Reply", "Repost", "Share", "Message",
                       "Start a post", "Easy Apply", "Apply now"):
            self.assertIsNotNone(
                m._linkedin_click_block_reason(LI, label), label)

    def test_read_actions_allowed(self):
        for label in ("See more comments", "… more", "Show translation",
                      "Open control menu for post by Budi", "Page 2",
                      "Jobs", "Search"):
            self.assertIsNone(
                m._linkedin_click_block_reason(LI, label), label)

    def test_other_hosts_untouched(self):
        self.assertIsNone(m._linkedin_click_block_reason(
            "https://x.com/home", "Comment"))
        self.assertIsNone(m._linkedin_click_block_reason(
            "https://www.facebook.com/", "Share"))

    def test_empty_label_unclassified(self):
        self.assertIsNone(m._linkedin_click_block_reason(LI, ""))


LI_ITEMS = {"surface": "feed", "items": [
    {"author": "Sari Contoh", "author_name": "Sari Contoh",
     "author_handle": "sari-contoh",
     "author_url": "https://www.linkedin.com/in/sari-contoh/",
     "headline": "Data Analyst", "text": "Postingan sintetis pertama.",
     "time": "4h •", "promoted": False, "url": "", "main": False,
     "kind": "post", "surface": "feed", "platform": "linkedin",
     "post_id": "", "card_token": "tokAAA", "truncated_text": True},
    {"author": "PT Contoh", "author_name": "PT Contoh",
     "author_handle": "pt-contoh", "headline": "Data Analyst",
     "text": "Data Analyst\nPT Contoh\nJakarta, Indonesia",
     "time": "2 days ago", "promoted": True,
     "url": "https://www.linkedin.com/jobs/view/1234567890/",
     "main": False, "kind": "job", "surface": "jobs",
     "platform": "linkedin", "post_id": "1234567890",
     "job_id": "1234567890", "company": "PT Contoh",
     "location": "Jakarta, Indonesia", "card_token": "",
     "truncated_text": False},
]}


def make_li_eval(rounds):
    it = iter(rounds)

    def fake_eval(ws_url, expr, timeout=10.0):
        if expr is m._LINKEDIN_JS:
            return next(it)
        if expr is m._REPLIES_JS:
            raise AssertionError("generic pass must not run on LinkedIn")
        if "location.href" in expr:
            return LI
        if "document.title" in expr:
            return "Feed | LinkedIn"
        return None
    return fake_eval


class SafeCollectLinkedInTest(unittest.TestCase):
    def test_merge_fields_and_provenance(self):
        m.SAFE_MODE = True
        m._cdp_eval = make_li_eval([LI_ITEMS])
        r = m.tool_browser_safe_collect({"max_items": 50})
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(r.get("returned"), 2)
        feed, job = r["items"]
        self.assertEqual(feed["kind"], "post")
        self.assertEqual(feed["card_token"], "tokAAA")
        self.assertEqual(feed["url"], "")
        self.assertTrue(feed["truncated_text"])
        self.assertEqual(job["kind"], "job")
        self.assertEqual(job["job_id"], "1234567890")
        self.assertTrue(all(it["provenance"] == "live-dom"
                            for it in r["items"]))
        self.assertTrue(all(it["platform"] == "linkedin"
                            for it in r["items"]))

    def test_scroll_dedupe_by_card_token(self):
        m.SAFE_MODE = True
        m._cdp_eval = make_li_eval([LI_ITEMS, LI_ITEMS])
        r = m.tool_browser_safe_collect(
            {"max_items": 50, "scroll_rounds": 1, "pause_s": 0.5})
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(r.get("total_found"), 2)


class LoginSduiTest(unittest.TestCase):
    def test_content_cards_mean_logged_in(self):
        verdict, summary = m._classify_login({
            "url": LI, "title": "Feed | LinkedIn", "articles": 0,
            "postLinks": 0, "contentCards": 7, "bodyChars": 900,
            "hasPasswordInput": False, "navLinks": 10})
        self.assertEqual(verdict, "logged_in")
        self.assertEqual(summary["contentCards"], 7)

    def test_checkpoint_url_is_wall(self):
        verdict, _ = m._classify_login({
            "url": "https://www.linkedin.com/uas/login",
            "title": "LinkedIn", "articles": 0, "postLinks": 0,
            "contentCards": 0, "bodyChars": 100,
            "hasPasswordInput": True, "navLinks": 0})
        self.assertEqual(verdict, "login_wall")


if __name__ == "__main__":
    unittest.main(verbosity=2)
