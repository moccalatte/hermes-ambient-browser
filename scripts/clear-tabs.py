#!/usr/bin/env python3
"""Close orphan Chrome tabs (CDP :9222) — v2 (R2-5, 2026-12-03).

What changed in v2 (P0 fix for the clear-tabs hook — the hook once
closed a user tab and an FB work tab, 2026-12-03 21:20:02 + 21:24:04
local time):

v1 closed EVERY page tab except the keep-list (leaving 1 tab only
when all of them would close). That is what killed work tabs:
another session's tabs and the user's tabs could not be told apart
from orphans. v2 closes only tabs PROVEN orphaned, and never closes:

1. Tabs matching the keep-list (~/.config/browser-tools/keep-tabs.txt).
2. The baseline chrome://newtab/ tab (the user's tab; also registered
   in the keep-list).
3. Tabs owned (own-tab) by an MCP server whose process is STILL
   ALIVE — read from STATE
   ~/.local/share/browser-tools/ambient-browser-tab.json
   (tabs{pid: tab} + seen{tab: pid}). Every live server is protected,
   not just one: several MCP servers can be alive at once (§3.2).
4. The last remaining tab (closing it makes Chrome quit — rule of
   2026-11-14).
5. Tabs whose origin cannot be proven (not keep-list, not own-tab,
   not blank, and their owner is not recorded dead). An unattributed
   tab may well be the user's — do NOT close it. This is deliberate:
   cleanup of unrecorded CLI tabs is NOT done here (it needs tab
   recording by the CLI driver — follow-up, see README).

What MAY close (must satisfy all of these):
- type=page, not keep-list, not chrome://newtab/;
- not a still-live server's own-tab; and
- (a) its owner is recorded in STATE (tabs/seen) and the owner pid
  is ALREADY DEAD, OR
  (b) its URL is about:blank (blank only appears from the agent path:
  /json/new or the MCP _managed_tab; the user's Ctrl+T opens
  chrome://newtab/, not about:blank);
- and after closing, >= 1 page tab still remains.

Deliberate note: created[] alone WITHOUT a dead owner is NOT enough
to close a non-blank tab — its owner server may still be alive and
its session may resume (that tab enters the next turn's baseline,
and the after-hook protects it). An orphan tab whose record was
already pruned and that is not blank is not closed here (the same
limitation as CLI tabs).

v2 REMOVES replacement-blank-tab creation (new_blank_tab): v1 made a
new blank first every time the last tab would close — and the
chrome-health.sh cron (every 5 minutes) calls this script while an
agent marker is <30 minutes old, so one orphan blank was swapped for
a new blank every 5 minutes (about:blank ID churn 21:28-21:38, proven
from chrome-health.log). v2 never creates a tab; when only 1 tab
remains, nothing closes.

D44 lock: when the lock is held by an owner other than "mcp" (e.g. a
CLI driver) and is not stale, this script closes NOTHING — CLI driver
tabs are not in STATE, so without the lock they could close by
mistake. Owner "mcp" is allowed (own-tab protection already handles
MCP sessions). --ignore-lock ignores this gate (manual use only).
When the lock status cannot be read, close NOTHING (fail-safe).

Callers: the clear-tabs-before-browser.py hook (pre_tool_call, every
turn), chrome-health.sh (5-minute cron), the ambient-browser plugin
(session_end). Every caller inherits the same protection because the
logic lives here.

Fail-safe: CDP unreachable / STATE unreadable -> close 0 tabs, print
a warning, exit 0 (a hook is never blocked). The output format is
kept (one "  CLOSE <id8> <url>" line per closed tab) so the hook that
counts them keeps working.
"""
import json
import os
import sys
import urllib.error
import urllib.request

CDP = "http://127.0.0.1:9222"
BASE = os.path.expanduser("~/.local/share/browser-tools")
KEEP_FILE = os.path.expanduser("~/.config/browser-tools/keep-tabs.txt")
STATE_FILE = os.path.join(BASE, "ambient-browser-tab.json")
LOCK_DIR = os.path.expanduser("~/workspace/d44-browser-lock")
NEWTAB_PREFIX = "chrome://newtab"
VERSION = "2.5"


def get(path):
    with urllib.request.urlopen(CDP + path, timeout=5) as r:
        return json.load(r)


def keep_patterns():
    pats = []
    if os.path.exists(KEEP_FILE):
        for line in open(KEEP_FILE):
            line = line.strip()
            if line and not line.startswith("#"):
                pats.append(line)
    return pats


def _pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _load_json_file(path):
    """dict/list from a JSON file, or None if missing / corrupt."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _registry():
    """(own_live, dead_owner) from STATE.

    own_live: tabs owned by an MCP process that is still alive.
    dead_owner: tabs whose owner (pid) is already dead.
    None when STATE is unreadable (fail-safe: the caller closes 0
    tabs). HYGIENE created_by_agent is NOT used to close: without an
    owner, a non-blank tab cannot be told apart from a user tab.
    """
    state = _load_json_file(STATE_FILE)
    if state is None:
        return None
    tabs = state.get("tabs") or {}
    seen = state.get("seen") or {}
    own_live, dead_owner = set(), set()
    for pid, tid in tabs.items():
        (own_live if _pid_alive(pid) else dead_owner).add(tid)
    for tid, pid in seen.items():
        (own_live if _pid_alive(pid) else dead_owner).add(tid)
    return own_live, dead_owner


def _lock_allows():
    """(allowed, reason). Uses the same D44 helper as the MCP server.

    Lock free -> allowed. Held by "mcp" -> allowed (own-tab
    protection covers MCP sessions). Held by another owner that is
    not stale -> DO NOT (that driver's tabs are not in STATE).
    Unreadable -> DO NOT.
    """
    try:
        # H6 (R4-7): d44_browser_lock.py now lives in tools/ (BASE/tools).
        sys.path.insert(0, os.path.join(BASE, "tools"))
        sys.path.insert(0, BASE)
        import d44_browser_lock
    except Exception as exc:
        return False, f"lock helper cannot be loaded ({exc})"
    try:
        st = d44_browser_lock.status(LOCK_DIR)
    except Exception as exc:
        return False, f"lock status cannot be read ({exc})"
    if not st.get("held"):
        return True, "lock free"
    holder = st.get("holder") or ""
    owner = holder.split(None, 1)[0] if holder.split() else "?"
    if owner == "mcp":
        return True, f"lock held by mcp ({holder[:60]})"
    if st.get("stale"):
        return True, f"lock stale ({holder[:60]})"
    return False, f"lock held by {holder[:80]}"


def decide(pages, keep_pats, own_live, dead_owner):
    """Pure: (to_close, kept, spared) from the CDP page list.

    pages: list of dicts {id, url}. kept: list of (url, reason).
    Rules: see the module docstring. NEVER closes the last tab.
    """
    kept, to_close = [], []
    for t in pages:
        tid = t.get("id")
        url = t.get("url", "")
        if any(p in url for p in keep_pats):
            kept.append((url, "keep-list"))
        elif url.startswith(NEWTAB_PREFIX):
            kept.append((url, "baseline-newtab"))
        elif tid in own_live:
            kept.append((url, "own-tab-live-server"))
        elif tid in dead_owner:
            to_close.append(t)
        elif url == "about:blank":
            to_close.append(t)
        else:
            kept.append((url, "unattributed (may be a user tab)"))
    spared = None
    if to_close and len(pages) - len(to_close) < 1:
        # Every page would close -> spare 1 (without making a new tab).
        spared = to_close[0]
        to_close.remove(spared)
        kept.append((spared.get("url", ""), "spare-last-tab"))
    return to_close, kept, spared


def close_target(tid):
    # /json/close: try GET first (old Chrome), then PUT if refused
    for method in ("GET", "PUT"):
        req = urllib.request.Request(CDP + "/json/close/" + tid, method=method)
        try:
            urllib.request.urlopen(req, timeout=5).read()
            return True
        except urllib.error.HTTPError as e:
            if e.code in (404, 405):
                continue
            raise
    return False


def main():
    dry = "--dry-run" in sys.argv
    ignore_lock = "--ignore-lock" in sys.argv
    print(f"clear-tabs v{VERSION}")
    if not ignore_lock:
        allowed, reason = _lock_allows()
        print(f"D44 lock: {reason}")
        if not allowed:
            print("closed (0): the lock forbids cleanup")
            return 0
    else:
        print("D44 lock: IGNORED (--ignore-lock)")
    reg = _registry()
    if reg is None:
        print("WARNING: own-tab STATE unreadable — closing 0 tabs (fail-safe)")
        return 0
    own_live, dead_owner = reg
    try:
        targets = get("/json/list")
    except Exception as exc:
        print(f"WARNING: CDP unreachable ({exc}) — closing 0 tabs")
        return 0
    pats = keep_patterns()
    pages = [t for t in targets if t.get("type") == "page"]
    to_close, kept, spared = decide(pages, pats, own_live, dead_owner)
    closed = []
    for t in to_close:
        url = t.get("url", "")
        if not dry:
            if not close_target(t["id"]):
                print("FAILED to close:", url[:80])
                continue
        closed.append((t["id"][:8], url))
    print("keep-list patterns:", len(pats))
    print(f"kept ({len(kept)}):")
    for u, why in kept:
        print(f"  KEEP [{why}] {u[:110]}")
    if spared is not None:
        print("  SPARE last tab (Chrome quits if closed):",
              (spared.get("url", "") or "")[:110])
    print(f"closed ({len(closed)}):")
    for tid8, u in closed:
        print("  CLOSE", tid8, u[:110])
    return 0


if __name__ == "__main__":
    sys.exit(main())
