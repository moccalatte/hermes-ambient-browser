#!/usr/bin/env python3
"""Hermes pre_tool_call hook: enforce the MCP browser tools for browsing.

Why: giving agents deterministic browser tools is not enough — for vague
tasks ("what's trending today?") the model keeps choosing browser_exec
instead, because tool_search is lexical and the model's habits win over
the catalog. Text rules alone do not steer selection, so this hook
enforces it in code.

Matcher config: `browser_exec`. Payload stdin JSON:
{hook_event_name, tool_name, tool_input, session_id, cwd, profile, extra}.

ALLOW (exit 0, "{}"): the call invokes an allow-listed workflow —
tool_input (serialised) contains one of ALLOW_MARKERS. The default
markers cover a scraper browser extension (`window.__scraperExt.xxx()`
calls and `scraper-bridge` references). If you run no such extension,
empty the tuple to block all browser_exec, or replace the markers with
your own extension's global (e.g. `window.__myExt`).

BLOCK (stdout {"action": "block", "message": ...} + exit 2): every other
browser_exec call. The message redirects the model to the ambient_browser
tools. computer_use is NOT matched (desktop fallback stays available).

Fail-open: any error -> exit 0, "{}". Blocks are logged to
~/.local/share/browser-tools/hook-browser-enforce.log (audit).
"""
import json
import sys
import time
from pathlib import Path

HOME = Path.home()
BASE = HOME / ".local" / "share" / "browser-tools"
LOG = BASE / "hook-browser-enforce.log"

ALLOW_MARKERS = ("__scraperExt", "scraper-bridge")

BLOCK_MSG = (
    "browser_exec is blocked for general browsing. Use the ambient_browser "
    "tools instead (find them with tool_search 'browser_open'): "
    "browser_open, browser_wait, browser_scroll, browser_click_post, "
    "browser_read, browser_click, browser_type, browser_back. "
    "browser_exec is allowed ONLY for allow-listed calls (by default: the "
    "scraper extension, window.__scraperExt)."
)


def _log(line: str) -> None:
    try:
        BASE.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {line}\n")
    except Exception:
        pass


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except Exception:
        print("{}")
        return 0
    try:
        if payload.get("tool_name") not in (None, "browser_exec"):
            print("{}")
            return 0
        tool_input = payload.get("tool_input")
        haystack = json.dumps(tool_input, default=str, ensure_ascii=False) if tool_input is not None else ""
        if any(m in haystack for m in ALLOW_MARKERS):
            print("{}")
            return 0
        _log(f"BLOCK session={payload.get('session_id')} input={haystack[:200]!r}")
        print(json.dumps({"action": "block", "message": BLOCK_MSG}, ensure_ascii=False))
        return 2
    except Exception:
        print("{}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
