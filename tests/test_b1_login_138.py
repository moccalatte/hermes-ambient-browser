#!/usr/bin/env python3
"""Unit tests for ambient-browser-mcp.py v1.3.9 login verdicts (B1,
added in v1.3.8).

Pure-function tests + settle-loop tests with _cdp_eval stubbed.
No Chrome needed.

Ground-truth fixtures come from the live CDP probe 2026-12-03
(~18:45 WIB, all six platforms logged in):
  X:        articles 9 (0 until ~6 s after readyState complete)
  Threads:  articles 0, postLinks 3, feed renders
  Facebook: articles 2, readyState stuck "interactive"
  Instagram: articles 4, feed text contains "masuk" / "Sign up"
  LinkedIn: articles 0, postLinks 0, long feed body, /feed/foryou/
  Reddit:   articles 38

Run:  python3 test_b1_login_138.py
Exits 0 when all checks pass, 1 on the first failure.
"""
import importlib.util
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "amb138", os.path.join(HERE, "..", "ambient-browser-mcp.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

CHECKS = []


def check(name, cond):
    CHECKS.append((name, bool(cond)))
    if not cond:
        print(f"FAIL: {name}")
        sys.exit(1)
    print(f"ok: {name}")


_real_sleep = time.sleep
time.sleep = lambda s: None  # settle loop polls without real waiting


def ev(articles=0, postLinks=0, bodyChars=0, hasPw=False, url="https://x.com/home",
       title="Home"):
    return {"title": title, "url": url, "readyState": "complete",
            "articles": articles, "postLinks": postLinks,
            "bodyChars": bodyChars, "hasPasswordInput": hasPw, "navLinks": 10}


# ---- _classify_login: ground-truth fixtures must all be logged_in ----
check("gt X logged in (9 articles)",
      m._classify_login(ev(articles=9, bodyChars=8000))[0] == "logged_in")
check("gt Threads logged in (0 articles, 3 post links)",
      m._classify_login(ev(articles=0, postLinks=3, bodyChars=6000,
                           url="https://www.threads.com/"))[0] == "logged_in")
check("gt Facebook logged in (2 articles)",
      m._classify_login(ev(articles=2, bodyChars=9000,
                           url="https://www.facebook.com/"))[0] == "logged_in")
check("gt Instagram logged in (4 articles, ad copy has login words)",
      m._classify_login(ev(articles=4, bodyChars=7000,
                           url="https://www.instagram.com/"))[0] == "logged_in")
check("gt LinkedIn logged in (0 articles, 0 post links, long body)",
      m._classify_login(ev(articles=0, postLinks=0, bodyChars=9000,
                           url="https://www.linkedin.com/feed/foryou/",
                           title="Feed | LinkedIn"))[0] == "logged_in")
check("gt Reddit logged in (38 articles)",
      m._classify_login(ev(articles=38, bodyChars=9000,
                           url="https://www.reddit.com/"))[0] == "logged_in")

# ---- _classify_login: wall candidates and unverified ----
check("login page: password input + no content -> login_wall",
      m._classify_login(ev(articles=0, bodyChars=300, hasPw=True,
                           url="https://x.com/i/flow/login"))[0] == "login_wall")
check("login URL + no content -> login_wall",
      m._classify_login(ev(articles=0, bodyChars=300, hasPw=False,
                           url="https://www.linkedin.com/uas/login"))[0]
      == "login_wall")
check("empty loading page (0/0, short body) -> unverified",
      m._classify_login(ev(articles=0, bodyChars=50))[0] == "unverified")
check("error evidence -> unverified, never a wall",
      m._classify_login({"error": "cdp timeout"})[0] == "unverified")
check("content wins over a stray password field",
      m._classify_login(ev(articles=5, bodyChars=8000, hasPw=True))[0]
      == "logged_in")
check("evidence summary carries the markers",
      m._classify_login(ev(articles=9, bodyChars=8000))[1]["articles"] == 9)

# ---- _settled_login_status: two agreeing probes required ----
calls = {"n": 0}


def fake_eval_seq(seq):
    def f(ws_url, expr, timeout=5.0):
        i = min(calls["n"], len(seq) - 1)
        calls["n"] += 1
        return dict(seq[i])
    return f


time.sleep = _real_sleep  # settle test uses real (short) timing
m._cdp_eval = fake_eval_seq([
    ev(articles=0, bodyChars=50),   # loading
    ev(articles=0, bodyChars=50),   # loading again (agree, not terminal)
    ev(articles=9, bodyChars=8000),  # content appears
    ev(articles=9, bodyChars=8000),  # confirms
])
calls["n"] = 0
st = m._settled_login_status("ws://x", wait_s=10.0, poll_s=0.2)
check("settle: slow feed -> logged_in after content confirms",
      st["verdict"] == "logged_in" and st["probes"] == 4)
time.sleep = lambda s: None

m._cdp_eval = fake_eval_seq([
    ev(articles=0, bodyChars=300, hasPw=True,
       url="https://x.com/i/flow/login"),
    ev(articles=0, bodyChars=300, hasPw=True,
       url="https://x.com/i/flow/login"),
])
calls["n"] = 0
st = m._settled_login_status("ws://x", wait_s=10.0, poll_s=0.2)
check("settle: real wall confirmed after 2 agreeing probes",
      st["verdict"] == "login_wall" and st["probes"] == 2)

m._cdp_eval = fake_eval_seq([ev(articles=0, bodyChars=50)])
calls["n"] = 0
st = m._settled_login_status("ws://x", wait_s=4.0, poll_s=0.2)
check("settle: never-settling page -> unverified, never login",
      st["verdict"] == "unverified" and st["probes"] >= 2)

# ---- _wall_from_login_status: login text markers never fire alone ----
check("wall gate: logged_in -> none",
      m._wall_from_login_status(
          {"verdict": "logged_in"}, "Home / X", "Log in Sign up", 9)[0]
      == "none")
check("wall gate: confirmed login_wall -> login",
      m._wall_from_login_status(
          {"verdict": "login_wall", "waited_s": 4, "probes": 2},
          "Log in to X", "Log in to X", 0)[0] == "login")
check("wall gate: unverified + 'Log in' text -> none + do-NOT-report hint",
      m._wall_from_login_status(
          {"verdict": "unverified", "waited_s": 6, "probes": 3},
          "Log in to X", "Log in to X to see more", 0)[1].find("do NOT") >= 0
      and m._wall_from_login_status(
          {"verdict": "unverified", "waited_s": 6, "probes": 3},
          "Log in to X", "Log in to X to see more", 0)[0] == "none")
check("wall gate: unverified + captcha text still reports captcha",
      m._wall_from_login_status(
          {"verdict": "unverified", "waited_s": 6, "probes": 3},
          "Verify", "Please verify you are human", 0)[0] == "captcha")

# ---- tool surface ----
names = [t[0] for t in m.TOOLS]
check("TOOLS exposes browser_login_status",
      "browser_login_status" in names)
check("VERSION is 1.4.0", m.VERSION == "1.4.0")
check("legacy _detect_wall unchanged (login page still classifies)",
      m._detect_wall("Log in to X", "Log in to X to see more", 0)[0]
      == "login")

print(f"\nALL {len(CHECKS)} B1 LOGIN CHECKS PASSED")
