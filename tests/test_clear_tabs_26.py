#!/usr/bin/env python3
"""Unit tests: tab attribution registry (clear-tabs v2.6, MCP 1.5.1).

No Chrome needed: CDP page lists are fabricated, STATE lives in a
temp dir. Covers the brief cases: unattributed tab stays, dead-owner
tab closes, keep-list stays, last tab never closes, corrupt registry
closes 0 and is never overwritten, prune drops only gone tabs.
Run: python3 tests/test_clear_tabs_26.py
"""
import importlib.util
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CHECKS = []


def load(name, rel):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(HERE, "..", rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def check(name, cond):
    CHECKS.append(name)
    if not cond:
        print(f"FAIL: {name}")
        sys.exit(1)
    print(f"ok: {name}")


ct = load("clear_tabs", "scripts/clear-tabs.py")
tmp = tempfile.mkdtemp()
ct.BASE = tmp
ct.STATE_FILE = os.path.join(tmp, "ambient-browser-tab.json")
DEAD = "99999999"
LIVE = str(os.getpid())


def page(tid, url):
    return {"id": tid, "type": "page", "url": url}


# --- decide(): the close rule is unchanged -------------------------
pages = [page("keep1", "https://example.com/keep"),
         page("newtab", "chrome://newtab/"),
         page("live1", "https://example.com/live"),
         page("dead1", "https://example.com/dead"),
         page("blank1", "about:blank"),
         page("anon1", "https://example.com/anon")]
to_close, kept, spared = ct.decide(
    pages, ["example.com/keep"], {"live1"}, {"dead1"})
check("dead-owner + blank close",
      {t["id"] for t in to_close} == {"dead1", "blank1"})
check("unattributed stays",
      any("anon" in u for u, w in kept if w.startswith("unattributed")))
check("keep-list stays", any(w == "keep-list" for _u, w in kept))
check("live-owner stays",
      any(w == "own-tab-live-server" for _u, w in kept))
to_close, kept, spared = ct.decide(
    [page("only", "about:blank")], [], set(), set())
check("last tab never closes", to_close == [] and spared is not None)

# --- registry: attribution records ---------------------------------
with open(ct.STATE_FILE, "w") as f:
    json.dump({"tabs": {LIVE: "live1"}, "seen": {"dead1": DEAD},
               "attribution": {
                   "attrlive": {"pid": LIVE, "session": "s1",
                                "ts": "t", "url": "about:blank",
                                "source": "test"},
                   "attrdead": {"pid": DEAD, "session": "s2",
                                "ts": "t", "url": "about:blank",
                                "source": "test"},
                   "both": {"pid": DEAD, "session": "s3", "ts": "t",
                            "url": "about:blank", "source": "test"}},
               "created": ["attrlive", "attrdead"]}, f)
# "both" also recorded under a live owner in seen: live wins.
state = json.load(open(ct.STATE_FILE))
state["seen"]["both"] = LIVE
json.dump(state, open(ct.STATE_FILE, "w"))
own_live, dead_owner = ct._registry()
check("attribution live owner protected",
      "attrlive" in own_live and "attrlive" not in dead_owner)
check("attribution dead owner closable", "attrdead" in dead_owner)
check("live record wins over stale dead record",
      "both" in own_live and "both" not in dead_owner)

# --- prune: only gone tabs -----------------------------------------
check("prune runs", ct._prune_registry({"live1", "attrlive"}) == 1)
state = json.load(open(ct.STATE_FILE))
check("prune keeps live attribution",
      set(state["attribution"]) == {"attrlive"})
check("prune drops gone seen/tabs/created",
      state["seen"] == {} and state["tabs"] == {LIVE: "live1"}
      and state["created"] == ["attrlive"])
check("prune no-op when nothing gone",
      ct._prune_registry({"live1", "attrlive"}) == 0)

# --- corrupt registry: close 0, never overwritten -------------------
with open(ct.STATE_FILE, "w") as f:
    f.write("{not json")
check("corrupt STATE -> registry None (close 0)",
      ct._registry() is None)
check("corrupt STATE -> prune skipped", ct._prune_registry(set()) == -1)
check("corrupt STATE untouched",
      open(ct.STATE_FILE).read() == "{not json")

# --- unattributed snapshot (>5 only) --------------------------------
kept = [(f"https://example.com/{i}", "unattributed (may be a user tab)")
        for i in range(6)]
snap = ct._snapshot_unattributed(pages, kept)
check("snapshot written for >5 unattributed",
      snap is not None and os.path.exists(snap)
      and len(json.load(open(snap))["unattributed"]) == 6)
check("no snapshot at <=5 unattributed",
      ct._snapshot_unattributed(pages, kept[:5]) is None)

# --- MCP: attribution record + corrupt-save refusal -----------------
m = load("amb", "ambient-browser-mcp.py")
m.BASE = m.Path(tmp)
m.STATE_FILE = m.Path(tmp) / "ambient-browser-tab.json"
state = {}
m._record_attribution(state, "tabX", "about:blank", "test")
rec = state["attribution"]["tabX"]
check("mcp attribution fields",
      rec["pid"] == str(os.getpid()) and rec["session"]
      and rec["ts"] and rec["url"] == "about:blank"
      and rec["source"] == "test")
m._record_attribution(state, "tabX", "https://example.com/", "test2")
check("mcp attribution not overwritten",
      state["attribution"]["tabX"]["url"] == "about:blank")
with open(m.STATE_FILE, "w") as f:
    f.write("{corrupt")
m._save_state({"tabs": {}})
check("mcp save refuses to overwrite corrupt STATE",
      open(m.STATE_FILE).read() == "{corrupt")

# --- plugin: tidy closes only dead-owner/blank ----------------------
pl = load("plugin", "plugin/__init__.py")
pl.BASE = pl.Path(tmp)
pl.STATE_FILE = pl.Path(tmp) / "ambient-browser-tab.json"
pl.KEEP_FILE = pl.Path(tmp) / "keep-tabs.txt"
pl.KEEP_FILE.write_text("example.com/keep\n")
fake_pages = [page("managed", "https://example.com/mine"),
              page("keep1", "https://example.com/keep"),
              page("live1", "https://example.com/live"),
              page("dead1", "https://example.com/dead"),
              page("anon1", "https://example.com/anon"),
              page("blank1", "about:blank"),
              page("newtab", "chrome://newtab/")]
closed = []
pl._list_pages = lambda: list(fake_pages)
pl._close_target = lambda tid: closed.append(tid) or True
with open(pl.STATE_FILE, "w") as f:
    json.dump({"managed": "managed", "created": ["dead1", "anon1"],
               "tabs": {LIVE: "live1"}, "seen": {},
               "attribution": {"dead1": {"pid": DEAD, "session": "s",
                                         "ts": "t", "url": "about:blank",
                                         "source": "test"}}}, f)
pl._tidy_tabs()
check("plugin tidy closes only dead-owner + blank",
      set(closed) == {"dead1", "blank1"})
state = json.load(open(pl.STATE_FILE))
check("plugin prune keeps live attribution records only",
      state["attribution"] == {} and state["tabs"] == {LIVE: "live1"})
# corrupt STATE: tidy closes 0
with open(pl.STATE_FILE, "w") as f:
    f.write("{corrupt")
closed.clear()
check("plugin corrupt STATE closes 0",
      pl._tidy_tabs() == 0 and closed == [])

print(f"\nALL PASS ({len(CHECKS)} checks)")
