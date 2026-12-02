#!/usr/bin/env python3
"""Unit tests for ambient-browser-mcp.py v1.3.1 — no Chrome needed.

CDP is stubbed out (module globals are monkeypatched); the pure
functions (wall detection, YouTube helpers, restore decision) and the
tool-level logic (scroll-to-end stop rules, reply dedupe/truncation,
locate, screenshot, protocol handling) are tested directly.

Run:  python3 tests/test_unit.py
Exits 0 when all checks pass, 1 on the first failure.
"""
import base64
import importlib.util
import json
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "amb", os.path.join(HERE, "..", "ambient-browser-mcp.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

CHECKS = []


def check(name, cond):
    CHECKS.append((name, bool(cond)))
    if not cond:
        print(f"FAIL: {name}")
        sys.exit(1)
    print(f"ok: {name}")


# Silence sleeps: the tools sleep between scrolls/expansions.
_real_sleep = time.sleep
time.sleep = lambda s: None

# Stub tab hygiene + managed tab (no CDP in unit tests).
m._tidy_tabs = lambda: 0
m._managed_tab = lambda: {"id": "tab1",
                          "webSocketDebuggerUrl": "ws://127.0.0.1:9222/x"}
m._note_current_url = lambda: None

# ---------------------------------------------------------------- wall
check("wall: X login page -> login",
      m._detect_wall("Log in to X", "Log in to X to see more", 0)[0] == "login")
check("wall: X login in Japanese -> login",
      m._detect_wall("Xにログイン", "ログインして続ける", 0)[0] == "login")
check("wall: login NOT flagged when articles loaded",
      m._detect_wall("Home / X", "Log in Sign up", 12)[0] == "none")
check("wall: captcha text -> captcha",
      m._detect_wall("Verify", "Please verify you are human", 0)[0] == "captcha")
check("wall: Cloudflare challenge -> challenge",
      m._detect_wall("Attention Required",
                     "Checking your browser before accessing", 0)[0] == "challenge")
check("wall: rate limit -> rate_limit",
      m._detect_wall("Error", "Rate limit exceeded, try later", 0)[0] == "rate_limit")
check("wall: X generic error -> error",
      m._detect_wall("X", "Something went wrong. Try reloading.", 0)[0] == "error")
check("wall: normal feed page -> none",
      m._detect_wall("Home / X", "hello world this is a post", 0)[0] == "none")
check("wall: empty page, no markers -> none",
      m._detect_wall("", "", 0)[0] == "none")
check("wall: hint is non-empty when a wall is found",
      bool(m._detect_wall("Log in to X", "Log in to X", 0)[1]))
check("wall: hint empty when clean",
      m._detect_wall("Home", "posts here", 5)[1] == "")

# ------------------------------------------------- v1.1.1 helpers (regression)
check("dedupe_titles keeps order, drops dups + durations",
      m.dedupe_titles(["A", "15.23", "B", "A", "1.00.30"]) == ["A", "B"])
check("is_youtube_home_url: home yes, watch no",
      m.is_youtube_home_url("https://www.youtube.com/")
      and not m.is_youtube_home_url("https://www.youtube.com/watch?v=abc")
      and m.is_youtube_home_url("https://www.youtube.com/feed/trending"))
check("youtube_titles_block empty when no titles",
      m.youtube_titles_block([], "https://www.youtube.com/") == "")
check("youtube_titles_block numbers titles, caps at 12",
      m.youtube_titles_block([f"T{i}" for i in range(15)],
                             "https://www.youtube.com/").count("\n") == 13)

# ------------------------------------------------- v1.1.0 restore decision (regression)
check("restore: no restore point -> None",
      m._decide_restore("https://a.com", "https://a.com", None) is None)
check("restore: already there -> None",
      m._decide_restore("https://a.com", "https://a.com",
                        "https://a.com") is None)
check("restore: user moved the tab -> None",
      m._decide_restore("https://user.com", "https://agent.com",
                        "https://before.com") is None)
check("restore: untouched agent tab -> restore_url",
      m._decide_restore("https://agent.com", "https://agent.com",
                        "https://before.com") == "https://before.com")

# ------------------------------------------------------------- tools/list
names = [t[0] for t in m.TOOLS]
check("21 tools registered", len(names) == 21)
check("tool names unique", len(set(names)) == len(names))
check("new tools present",
      all(n in names for n in ("browser_scroll_to_end",
                               "browser_read_replies", "browser_locate",
                               "browser_screenshot", "browser_safe_collect",
                               "browser_safe_mode")))
check("old tools still present",
      all(n in names for n in ("browser_open", "browser_wait",
                               "browser_scroll", "browser_click_post",
                               "browser_read", "browser_click",
                               "browser_type", "browser_back",
                               "browser_list_tabs", "browser_done")))
resp = m._handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
listed = resp["result"]["tools"]
check("tools/list returns 21 tools", len(listed) == 21)
check("every description carries the VIA_TOOL_CALL prefix",
      all(t["description"].startswith(m.VIA_TOOL_CALL) for t in listed))
check("initialize echoes a known protocol version",
      m._handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2024-11-05"}}
                )["result"]["protocolVersion"] == "2024-11-05")
check("ping returns empty result",
      m._handle({"jsonrpc": "2.0", "id": 1, "method": "ping"})["result"] == {})
check("unknown tool call is an error, not a crash",
      m._handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                 "params": {"name": "browser_nope", "arguments": {}}}
                )["result"]["isError"] is True)
check("server version is 1.3.1", m.VERSION == "1.3.1")

# ------------------------------------------------------- scroll_to_end
# Scripted metrics: (scrollHeight, articles, body_chars, scrollY, vh).
# Each _cdp_eval call with the metrics JS pops the next snapshot; the
# scrollBy eval returns None.
METRICS = {}


def make_metrics_eval(script):
    it = iter(script)

    def fake_eval(ws_url, expr, timeout=5.0):
        if "scrollHeight" in expr and "scrollY" in expr:
            h, a, b, y, vh = next(it)
            return {"h": h, "a": a, "b": b, "y": y, "vh": vh}
        return None
    return fake_eval


# Case 1: page grows twice, then stalls — but never reaches the bottom
# (tall page, scrollY still climbing): stall_rounds ends it.
m._cdp_eval = make_metrics_eval([
    (5000, 5, 100, 0, 500),     # initial
    (5000, 5, 100, 500, 500),   # scroll 1: stall 1
    (5000, 5, 100, 1000, 500),  # scroll 2: stall 2
    (5000, 5, 100, 1500, 500),  # scroll 3: stall 3 -> end
])
r = m.tool_browser_scroll_to_end({"max_scrolls": 20, "stall_rounds": 3,
                                  "pause_s": 0.5})
check("scroll_to_end: stalls to reached_end",
      r.get("ok") and r.get("reached_end") is True)
check("scroll_to_end: 3 scrolls done", r.get("scrolled") == 3)
check("scroll_to_end: final article count reported", r.get("articles") == 5)

# Case 1b: growth then bottom reached + no growth -> ends at the bottom.
m._cdp_eval = make_metrics_eval([
    (1000, 5, 100, 0, 500),     # initial
    (1500, 8, 200, 500, 500),   # scroll 1: grew
    (2000, 12, 300, 1000, 500),  # scroll 2: grew
    (2000, 12, 300, 1500, 500),  # scroll 3: stall 1, at bottom -> end
])
r = m.tool_browser_scroll_to_end({"max_scrolls": 20, "stall_rounds": 3,
                                  "pause_s": 0.5})
check("scroll_to_end: bottom + stall ends it",
      r.get("ok") and r.get("reached_end") is True
      and r.get("scrolled") == 3 and r.get("articles") == 12)

# Case 2: short page already at the bottom -> 0 scrolls, reached_end.
m._cdp_eval = make_metrics_eval([(800, 3, 50, 0, 900)])
r = m.tool_browser_scroll_to_end({})
check("scroll_to_end: short page ends immediately",
      r.get("ok") and r.get("reached_end") is True
      and r.get("scrolled") == 0)

# Case 3: page keeps growing forever -> stops at max_scrolls, not ended.
growing = [(1000 + 500 * i, 5 + i, 100 + 50 * i, 500 * i, 500)
           for i in range(12)]
m._cdp_eval = make_metrics_eval(growing)
r = m.tool_browser_scroll_to_end({"max_scrolls": 4, "stall_rounds": 3})
check("scroll_to_end: infinite feed stops at budget, not ended",
      r.get("ok") and r.get("reached_end") is False
      and r.get("scrolled") == 4)

# Case 4: clamping — max_scrolls=1000 becomes 40 (script long enough).
m._cdp_eval = make_metrics_eval(
    [(1000 + 10 * i, 5, 100, 0, 500) for i in range(50)])
r = m.tool_browser_scroll_to_end({"max_scrolls": 1000, "stall_rounds": 5})
check("scroll_to_end: max_scrolls clamps to 40", r.get("scrolled") == 40)

# --------------------------------------------------------- read_replies
ITEMS_0 = {"items": [
    {"author": "Alice", "text": "main post", "time": "2026-12-03T00:00:00Z",
     "url": "https://x.com/a/status/1", "main": True},
    {"author": "Bob", "text": "reply one", "time": "",
     "url": "https://x.com/b/status/2", "main": False},
]}
ITEMS_1 = {"items": [
    {"author": "Bob", "text": "reply one", "time": "",
     "url": "https://x.com/b/status/2", "main": False},  # dup
    {"author": "Carol", "text": "reply two", "time": "",
     "url": "https://x.com/c/status/3", "main": False},
]}
ITEMS_EMPTY = {"items": []}


def make_replies_eval(replies_script, expand_script):
    ri, ei = iter(replies_script), iter(expand_script)

    def fake_eval(ws_url, expr, timeout=10.0):
        if expr is m._REPLIES_JS:
            return next(ri)
        if expr is m._EXPAND_REPLIES_JS:
            return next(ei)
        if "location.href" in expr:
            return "https://x.com/a/status/1"
        if "document.title" in expr:
            return "post"
        return None
    return fake_eval


m._cdp_eval = make_replies_eval([ITEMS_0, ITEMS_1, ITEMS_EMPTY],
                                [1, 0])
r = m.tool_browser_read_replies({"max_replies": 50, "expand_rounds": 3})
check("read_replies: dedupes across rounds (3 unique)",
      r.get("ok") and r.get("total_found") == 3 and r.get("returned") == 3)
check("read_replies: main post flagged",
      r["replies"][0].get("main") is True)
check("read_replies: exhausted page -> more_remaining false",
      r.get("more_remaining") is False and r.get("truncated") is False)
check("read_replies: author/text/url/main/promoted fields present",
      all(set(("author", "text", "url", "main", "promoted")) <= set(it)
          for it in r["replies"]))

# Truncation by max_replies.
many = {"items": [{"author": f"U{i}", "text": f"r{i}", "time": "",
                   "url": f"https://x.com/u/status/{i}", "main": False}
                  for i in range(8)]}
m._cdp_eval = make_replies_eval([many], [])
r = m.tool_browser_read_replies({"max_replies": 5, "expand_rounds": 0})
check("read_replies: max_replies truncates + flags more",
      r.get("returned") == 5 and r.get("truncated") is True
      and r.get("more_remaining") is True)
# (real clamp check: max_replies=1 with 8 items must return 5, not 1)
m._cdp_eval = make_replies_eval([many], [])
r = m.tool_browser_read_replies({"max_replies": 1, "expand_rounds": 0})
check("read_replies: max_replies=1 clamps to 5", r.get("returned") == 5)

# Char budget: 20 replies x 1000 chars (the JS cap) -> kept under ~12000.
big = {"items": [{"author": "U", "text": "x" * 3000, "time": "",
                  "url": f"https://x.com/u/status/{i}", "main": False}
                 for i in range(20)]}
m._cdp_eval = make_replies_eval([big], [])
r = m.tool_browser_read_replies({"max_replies": 50, "expand_rounds": 0})
total_chars = sum(len(it["text"]) for it in r["replies"])
check("read_replies: char budget bounds the payload",
      total_chars <= 12000 and r.get("truncated") is True)

# -------------------------------------------------------------- locate
m._cdp_eval = lambda ws, expr, timeout=10.0: {
    "x": 900, "y": 400, "width": 80, "height": 30,
    "viewport_x": 340, "viewport_y": 215, "in_viewport": True,
    "matched": "Search", "tag": "INPUT"}
r = m.tool_browser_locate({"text": "Search"})
check("locate: returns screen coords + matched label",
      r.get("ok") and r.get("x") == 900 and r.get("y") == 400
      and r.get("matched") == "Search" and r.get("in_viewport") is True)
m._cdp_eval = lambda ws, expr, timeout=10.0: {
    "x": 900, "y": 2000, "width": 80, "height": 30,
    "viewport_x": 340, "viewport_y": 1815, "in_viewport": False,
    "matched": "Footer link", "tag": "A"}
r = m.tool_browser_locate({"selector": "a.footer"})
check("locate: out-of-viewport still returns coords + hint",
      r.get("ok") and r.get("in_viewport") is False
      and "scroll" in r.get("hint", "").lower())
m._cdp_eval = lambda ws, expr, timeout=10.0: None
r = m.tool_browser_locate({"text": "nothing here"})
check("locate: no match is ok=false", r.get("ok") is False)
r = m.tool_browser_locate({})
check("locate: needs text or selector", r.get("ok") is False)

# ---------------------------------------------------------- screenshot
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def fake_cdp_call(ws_url, method, params=None, timeout=15.0):
    assert method == "Page.captureScreenshot"
    return {"data": base64.b64encode(PNG_1X1).decode()}


m._cdp_call = fake_cdp_call
m._cdp_eval = lambda ws, expr, timeout=5.0: (
    "https://example.com/" if "location.href" in expr else
    "Example" if "document.title" in expr else
    945 if "innerWidth" in expr else 890 if "innerHeight" in expr else None)
tmpbase = tempfile.mkdtemp(prefix="amb-test-")
m.BASE = m.Path(tmpbase)
r = m.tool_browser_screenshot({})
shot = r.get("path", "")
check("screenshot: ok + PNG bytes + dims",
      r.get("ok") and r.get("bytes") == len(PNG_1X1)
      and r.get("width") == 945 and r.get("height") == 890)
check("screenshot: file exists and is a PNG",
      shot and os.path.exists(shot)
      and open(shot, "rb").read(8) == b"\x89PNG\r\n\x1a\n")
check("screenshot: path under BASE/screenshots",
      "/screenshots/" in shot)
# Prune: 25 fake old shots -> only 20 newest kept.
import pathlib
shots_dir = pathlib.Path(tmpbase) / "screenshots"
for i in range(25):
    p = shots_dir / f"browser-20260101-0000{i:02d}.png"
    p.write_bytes(PNG_1X1)
    os.utime(p, (1000000 + i, 1000000 + i))
r = m.tool_browser_screenshot({})
kept = sorted(shots_dir.glob("browser-*.png"))
check("screenshot: prune keeps newest 20",
      len(kept) == 20)

# ------------------------------------------------- wall wiring (open/wait)
m.BASE = m.Path(tmpbase)  # keep BASE isolated from the real one
m._navigate_and_wait = lambda tab, url, wait_s=8.0: {
    "url": url, "title": "Log in to X",
    "requested_url": url, "redirected": False}
m._page_probe = lambda ws: ("Log in to X", 0, "Log in to X to see more")
r = m.tool_browser_open({"url": "https://x.com/home"})
check("browser_open: login wall reported, not hidden",
      r.get("ok") and r.get("wall") == "login"
      and "Login wall" in r.get("wall_hint", ""))
m._page_probe = lambda ws: ("Home / X", 12, "some posts here")
r = m.tool_browser_open({"url": "https://x.com/home"})
check("browser_open: clean page reports wall=none",
      r.get("ok") and r.get("wall") == "none")

# browser_wait with 0 matches + login probe -> wall=login.
m._page_probe = lambda ws: ("Log in to X", 0, "Log in to X to see more")
m._cdp_eval = lambda ws, expr, timeout=5.0: 0
r = m.tool_browser_wait({"selector": "article", "timeout_s": 5})
check("browser_wait: 0 matches + wall probe -> wall=login",
      r.get("ok") and r.get("ready") is False and r.get("wall") == "login")
m._page_probe = lambda ws: ("Home", 0, "empty page, nothing here")
r = m.tool_browser_wait({"selector": "article", "timeout_s": 5})
check("browser_wait: 0 matches, no wall -> hint says selector may be wrong",
      r.get("wall") == "none" and "selector" in r.get("wall_hint", ""))

# ------------------------------------------------- safe-scrape (D41, v1.3.0)
check("safe: env default is on",
      m._safe_mode_from_env({}) is True)
check("safe: env 0/false/off disable",
      m._safe_mode_from_env({"BROWSER_SAFE_SCRAPE": "0"}) is False
      and m._safe_mode_from_env({"BROWSER_SAFE_SCRAPE": "false"}) is False
      and m._safe_mode_from_env({"BROWSER_SAFE_SCRAPE": "off"}) is False)
check("safe: env 1/anything-else keeps on",
      m._safe_mode_from_env({"BROWSER_SAFE_SCRAPE": "1"}) is True
      and m._safe_mode_from_env({"BROWSER_SAFE_SCRAPE": "yes"}) is True)
check("safe: module default is on", m.SAFE_MODE is True)

r = m.tool_browser_safe_mode({})
check("safe_mode tool: reports on + env source",
      r.get("ok") and r.get("safe_mode") is True
      and "BROWSER_SAFE_SCRAPE" in r.get("source", ""))
r = m.tool_browser_safe_mode({"set": "off"})
check("safe_mode tool: set off flips process mode",
      r.get("ok") and r.get("safe_mode") is False
      and m.SAFE_MODE is False)
r = m.tool_browser_safe_mode({"set": "maybe"})
check("safe_mode tool: bad value is ok=false",
      r.get("ok") is False)
m.tool_browser_safe_mode({"set": "on"})
check("safe_mode tool: set on restores", m.SAFE_MODE is True)

SAFE_ITEMS = {"items": [
    {"author": "Alice", "text": "first post", "time": "2026-12-03",
     "url": "https://x.com/a/status/1", "main": True, "promoted": False},
    {"author": "Bob", "text": "second post", "time": "",
     "url": "https://x.com/b/status/2", "main": False, "promoted": False},
]}


def make_safe_eval(items_script, expand_ret=0):
    it = iter(items_script)

    def fake_eval(ws_url, expr, timeout=10.0):
        if expr is m._REPLIES_JS:
            return next(it)
        if expr is m._EXPAND_REPLIES_JS:
            return expand_ret
        if "location.href" in expr:
            return "https://x.com/home"
        if "document.title" in expr:
            return "Home / X"
        return None
    return fake_eval


# Safe ON + url argument -> refused, nothing navigated.
m.SAFE_MODE = True
navigated = []
m._navigate_and_wait = lambda tab, url, wait_s=8.0: navigated.append(url) or {
    "url": url, "title": "t", "requested_url": url, "redirected": False}
m._cdp_eval = make_safe_eval([SAFE_ITEMS])
r = m.tool_browser_safe_collect(
    {"url": "https://x.com/home", "max_items": 10})
check("safe_collect ON + url -> refused, no navigation",
      r.get("ok") is False and "safe mode" in r.get("error", "")
      and navigated == [])

# Safe ON + force_expand -> refused.
r = m.tool_browser_safe_collect({"force_expand": True})
check("safe_collect ON + force_expand -> refused",
      r.get("ok") is False and "force_expand" in r.get("error", ""))

# Safe ON, no url -> collects from current DOM, provenance stamped.
m._cdp_eval = make_safe_eval([SAFE_ITEMS])
r = m.tool_browser_safe_collect({"max_items": 50})
check("safe_collect ON: collects 2 items from current DOM",
      r.get("ok") and r.get("returned") == 2 and r.get("total_found") == 2)
check("safe_collect ON: every item provenance live-dom",
      all(it.get("provenance") == "live-dom" for it in r["items"])
      and all(it.get("page_url") == "https://x.com/home"
              for it in r["items"])
      and all(it.get("collected_at") for it in r["items"]))
check("safe_collect ON: result carries safe_mode + provenance",
      r.get("safe_mode") is True and r.get("provenance") == "live-dom")

# Safe ON, scroll rounds harvest more (dedupe across rounds).
m._cdp_eval = make_safe_eval([SAFE_ITEMS, {"items": [
    {"author": "Bob", "text": "second post", "time": "",
     "url": "https://x.com/b/status/2", "main": False, "promoted": False},
    {"author": "Carol", "text": "third post", "time": "",
     "url": "https://x.com/c/status/3", "main": False, "promoted": False},
]}])
r = m.tool_browser_safe_collect({"max_items": 50, "scroll_rounds": 1,
                                 "pause_s": 0.5})
check("safe_collect ON: scroll harvest dedupes (3 unique)",
      r.get("ok") and r.get("total_found") == 3)

# Safe ON, wall + 0 items -> honest refusal, not empty success.
m._cdp_eval = make_safe_eval([{"items": []}])
m._page_probe = lambda ws: ("Log in to X", 0, "Log in to X to see more")
r = m.tool_browser_safe_collect({})
check("safe_collect ON: login wall + 0 items -> refused with wall",
      r.get("ok") is False and "login" in r.get("error", "").lower())

# Safe OFF + url -> navigates, then collects (old lax behaviour).
m.SAFE_MODE = False
m._cdp_eval = make_safe_eval([SAFE_ITEMS])
r = m.tool_browser_safe_collect(
    {"url": "https://x.com/home", "max_items": 10})
check("safe_collect OFF + url -> navigates + collects",
      r.get("ok") and r.get("returned") == 2
      and navigated == ["https://x.com/home"]
      and r.get("safe_mode") is False
      and "OFF" in r.get("provenance_note", ""))
m.SAFE_MODE = True  # restore default for the rest of the suite

# v1.3.1 (Ronde 2, D41): on Facebook, safe_collect merges group
# attribution — author becomes the PERSON, group_name/group_slug ride
# along; non-group posts stay empty (never guessed).
FB_ITEMS = {"items": [
    {"author": "Jual Beli iPhone Jabodetabek", "text": "Jual iPhone 13 mulus harga nego tipis sekali",
     "time": "2026-12-03", "url": "https://www.facebook.com/groups/123/posts/456/",
     "main": False, "promoted": False},
    {"author": "Budi Santoso", "text": "Pagi yang cerah untuk ngoding hari ini",
     "time": "2026-12-03", "url": "https://www.facebook.com/budi/posts/789/",
     "main": False, "promoted": False},
]}
FB_ROWS = {"rows": [
    {"url": "https://www.facebook.com/groups/123/posts/456/",
     "text_key": "nayla azzahra|jual iphone 13 mulus harga nego tipis sekali",
     "author_name": "Nayla Azzahra",
     "group_name": "Jual Beli iPhone Jabodetabek", "group_slug": "123"},
    {"url": "https://www.facebook.com/budi/posts/789/",
     "text_key": "budi santoso|pagi yang cerah untuk ngoding hari ini",
     "author_name": "Budi Santoso", "group_name": "", "group_slug": ""},
]}


def make_fb_eval():
    def fake_eval(ws_url, expr, timeout=10.0):
        if expr is m._REPLIES_JS:
            return FB_ITEMS
        if expr is m._FB_GROUP_JS:
            return FB_ROWS
        if "location.href" in expr:
            return "https://www.facebook.com/"
        if "document.title" in expr:
            return "Facebook"
        return None
    return fake_eval


m._cdp_eval = make_fb_eval()
r = m.tool_browser_safe_collect({"max_items": 50})
check("safe_collect FB: group post carries group + person author",
      r.get("ok") and r.get("returned") == 2
      and r["items"][0].get("group_name") == "Jual Beli iPhone Jabodetabek"
      and r["items"][0].get("group_slug") == "123"
      and r["items"][0].get("author_name") == "Nayla Azzahra"
      and r["items"][0].get("author") == "Nayla Azzahra")
check("safe_collect FB: non-group post has no group fields",
      r["items"][1].get("author_name") == "Budi Santoso"
      and not r["items"][1].get("group_name")
      and not r["items"][1].get("group_slug"))
check("safe_collect FB: provenance still live-dom",
      all(it.get("provenance") == "live-dom" for it in r["items"]))

# browser_read stamps provenance + safe_mode stamped.
m._cdp_eval = lambda ws, expr, timeout=10.0: (
    "https://x.com/home" if "location.href" in expr else
    "Home / X" if "document.title" in expr else
    "hello post here" if "innerText" in expr else 3)
r = m.tool_browser_read({})
check("browser_read: provenance + safe_mode stamped",
      r.get("ok") and r.get("provenance") == "live-dom"
      and r.get("safe_mode") is True and r.get("wall") == "none")

# browser_read_replies stamps provenance + the expand note.
m._cdp_eval = make_replies_eval([ITEMS_0], [])
r = m.tool_browser_read_replies({"max_replies": 50, "expand_rounds": 0})
check("read_replies: provenance stamped + expand note",
      r.get("ok") and r.get("provenance") == "live-dom"
      and "show more replies" in r.get("provenance_note", ""))

time.sleep = _real_sleep
print(f"\n{len(CHECKS)} checks passed")
