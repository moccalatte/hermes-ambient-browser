#!/usr/bin/env python3
"""cdp_point.py — SCREEN coordinates of a Chrome page element (CDP
read-only).

PROBLEM solved: getBoundingClientRect() yields VIEWPORT coordinates
(relative to the page area), NOT screen coordinates. xdotool needs
SCREEN coordinates. The user's Chrome is a FLOATING window (not
fullscreen): the window position + browser UI height must be added.
Using the raw rect as screen coordinates misses ~560px to the left +
~185px up (proven live 2026-11-14: the click landed on the wallpaper,
scrolling 100x did not move the page because the mouse was outside
the window).

Formula (computed live on every call — the user can move the window):
  screen_x = window.screenX + (outerWidth - innerWidth)/2 + rect.x
  screen_y = window.screenY + (outerHeight - innerHeight) + rect.y
  (2026-11-14: screenX=560, screenY=42, outer 945x1033, inner 945x890
   -> offset x +560, offset y +185; devicePixelRatio 1, so CSS px ==
   screen px. If the user maximises the window, the formula stays
   correct.)

Usage:
  cdp_point.py "<css-selector>"   -> centre of the FIRST LINE BOX of
                                     the first element
                                     (getClientRects()[0] — for a link
                                     wrapping 2 lines, the
                                     getBoundingClientRect centre can
                                     fall outside the element), prints
                                     "X Y"
  cdp_point.py --expr "<js>"      -> JS must return {x, y} viewport,
                                     prints "X Y" (already corrected)
  cdp_point.py --eval "<js>"      -> print the raw value (JSON) — to
                                     read scrollY, metrics, etc.
  Every mode is READ-ONLY (Runtime.evaluate). Click/scroll/type stay
  via human_input.py / computer_use — NEVER via CDP.

Exit: 0 OK; 1 CDP unreachable / element not found; 2 element outside
the visible viewport (scroll first with human_input.py, then call
again).
"""
import asyncio
import json
import sys
import urllib.request
import websockets

CDP_LIST = "http://127.0.0.1:9222/json/list"


def page_target():
    try:
        with urllib.request.urlopen(CDP_LIST, timeout=10) as r:
            pages = [t for t in json.load(r) if t["type"] == "page"]
    except Exception as e:
        sys.exit(f"error: CDP :9222 unreachable: {e}")
    if not pages:
        sys.exit("error: no page tab in Chrome")
    return pages[0]


async def cdp_eval(expr):
    tab = page_target()
    try:
        async with websockets.connect(tab["webSocketDebuggerUrl"],
                                      max_size=10 * 1024 * 1024) as ws:
            await ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                                      "params": {"expression": expr,
                                                 "returnByValue": True}}))
            while True:
                m = json.loads(await ws.recv())
                if m.get("id") == 1:
                    if "exceptionDetails" in m["result"]:
                        raise RuntimeError(
                            str(m["result"]["exceptionDetails"])[:300])
                    return m["result"]["result"].get("value")
    except Exception as e:
        sys.exit(f"error: CDP evaluate failed: {e}")


OFFSET_JS = ("const ox = window.screenX + (window.outerWidth - window.innerWidth) / 2;"
             " const oy = window.screenY + (window.outerHeight - window.innerHeight);")


def run(expr):
    return asyncio.run(cdp_eval(expr))


def main(argv):
    if len(argv) == 2 and not argv[1].startswith("--"):
        sel = argv[1]
        js = ("(() => { const el = document.querySelector(%s);"
              " if (!el) return {error: %s};"
              " const rs = el.getClientRects();"
              " if (!rs.length) return {error: 'element has no visible box'};"
              " const r = rs[0]; %s"
              " const cx = r.x + r.width / 2, cy = r.y + r.height / 2;"
              " if (cx < 0 || cy < 0 || cx > window.innerWidth || cy > window.innerHeight)"
              " return {error: 'element outside the visible viewport"
              " — scroll first'};"
              " return {x: Math.round(ox + cx), y: Math.round(oy + cy)}; })()"
              % (json.dumps(sel), json.dumps("element not found: " + sel),
                 OFFSET_JS))
        v = run(js)
    elif len(argv) == 3 and argv[1] == "--expr":
        js = ("(() => { const p = (%s); %s"
              " if (p.x < 0 || p.y < 0 || p.x > window.innerWidth || p.y > window.innerHeight)"
              " return {error: 'point outside the visible viewport — scroll first'};"
              " return {x: Math.round(ox + p.x), y: Math.round(oy + p.y)}; })()"
              % (argv[2], OFFSET_JS))
        v = run(js)
    elif len(argv) == 3 and argv[1] == "--eval":
        v = run(argv[2])
        print(json.dumps(v, ensure_ascii=False))
        return 0
    else:
        print(__doc__.split("Usage:")[0].strip())
        print("Usage: cdp_point.py \"<css-selector>\" | "
              "--expr \"<js {x,y}>\" | --eval \"<js>\"")
        return 2
    if isinstance(v, dict) and "error" in v:
        print("error:", v["error"])
        return 2 if "outside the visible viewport" in v["error"] else 1
    print(f"{v['x']} {v['y']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
