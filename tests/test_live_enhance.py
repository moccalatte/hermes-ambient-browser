#!/usr/bin/env python3
"""Live test of ambient-browser-mcp.py v1.2.0 new tools + wall detection.

Runs the MCP server over stdio against the real Chrome (CDP :9222).
Isolate it from the live agent state with a scratch HOME:
  HOME=/tmp/b3test python3 tests/test_live_enhance.py
(the server then uses its own managed tab + state file; Dre's tabs are
never touched, and the test tab is restored to about:blank on exit).

Scenarios (all read-only — no posts, comments, likes, or DMs):
- tools/list: 14 tools, server version 1.2.0
- scroll_to_end on a tiny finite page -> reached_end=true, 0 scrolls
- scroll_to_end on a long finite page (Wikipedia) -> reached_end=true
- YouTube home: wait -> screenshot (PNG on disk) -> locate "Search"
  (screen coords inside the display)
- X home: wait -> click_post 0 -> read_replies (structured, main
  flagged, total_found >= 1). If X shows a wall instead, the test
  passes only when the wall is honestly reported (wall != none).
- Wall detector, deterministic positives: a local HTTP fixture server
  serves a fake login wall + a fake captcha page -> wall=login /
  wall=captcha; a clean fixture page -> wall=none.
- Wall consistency on the real X login URL: whatever it loads (login
  wall when logged out, home feed when logged in), wall==none must
  agree with content actually loading.

Prints each raw result — exit 0 only if ALL pass.
"""
import http.server
import json
import os
import socketserver
import subprocess
import sys
import threading

SERVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                      "ambient-browser-mcp.py")

FIXTURES = {
    "/wall-login.html": ("Log in to X",
                         "<h1>Log in to X</h1><p>Log in to X to see more</p>"),
    "/wall-captcha.html": ("Verify",
                           "<h1>Verify you are human</h1><p>Please complete "
                           "the captcha below.</p>"),
    "/clean.html": ("Clean page",
                    "<h1>Hello</h1><p>Some normal content here.</p>"
                    "<article><p>A real article element.</p></article>"),
}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        title, body = FIXTURES.get(self.path, ("Not found", "<p>404</p>"))
        html = ("<!doctype html><html><head><title>" + title +
                "</title></head><body>" + body + "</body></html>")
        self.send_response(200 if self.path in FIXTURES else 404)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(html.encode())))
        self.end_headers()
        self.wfile.write(html.encode())

    def log_message(self, *a):
        pass


def start_fixture_server():
    httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, port


def send(proc, rid, name, args):
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid,
                                 "method": "tools/call",
                                 "params": {"name": name,
                                            "arguments": args}}) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    if not line:
        raise RuntimeError(f"no reply for {name} (server died?)")
    res = json.loads(line)
    text = res["result"]["content"][0]["text"]
    out = json.loads(text)
    print(f"[{name} {args}] -> ok={out.get('ok')} {str(out)[:300]}")
    return out


def display_size():
    try:
        out = subprocess.run(["xdotool", "getdisplaygeometry"],
                             capture_output=True, text=True, timeout=10,
                             env={**os.environ, "DISPLAY": ":1"})
        w, h = out.stdout.split()
        return int(w), int(h)
    except Exception:
        return 3000, 2000  # fallback: loose bounds


def main():
    proc = subprocess.Popen(
        [sys.executable, SERVER],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True)
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1,
                                 "method": "initialize",
                                 "params": {"protocolVersion": "2024-11-05",
                                            "capabilities": {},
                                            "clientInfo": {"name": "b3test",
                                                           "version": "0"}}}) + "\n")
    proc.stdin.flush()
    init = json.loads(proc.stdout.readline())
    print("serverInfo:", init["result"]["serverInfo"])
    proc.stdin.write(json.dumps({"jsonrpc": "2.0",
                                 "method": "notifications/initialized"}) + "\n")
    proc.stdin.flush()
    ok = True
    rid = 2

    def call(name, args):
        nonlocal rid
        r = send(proc, rid, name, args)
        rid += 1
        return r

    def expect(name, cond, detail=""):
        nonlocal ok
        print(f"  {'PASS' if cond else 'FAIL'}: {name} {detail}")
        ok &= bool(cond)

    # --- tools/list: 14 tools, v1.2.0 ---
    print("--- tools/list ---")
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid,
                                 "method": "tools/list"}) + "\n")
    proc.stdin.flush()
    rid += 1
    listed = json.loads(proc.stdout.readline())["result"]["tools"]
    expect("tools/list has 14 tools", len(listed) == 14, f"got {len(listed)}")
    expect("server version is 1.2.0",
           init["result"]["serverInfo"].get("version") == "1.2.0")

    # --- scroll_to_end: tiny finite page ---
    print("--- scroll_to_end (tiny page) ---")
    r = call("browser_open", {"url": "https://example.com/"})
    expect("open example.com ok + wall none",
           r.get("ok") and r.get("wall") == "none", str(r)[:160])
    r = call("browser_scroll_to_end", {"max_scrolls": 5, "stall_rounds": 2})
    expect("tiny page reaches end with 0 scrolls",
           r.get("ok") and r.get("reached_end") is True
           and r.get("scrolled") == 0, str(r)[:160])

    # --- scroll_to_end: long finite page (Wikipedia) ---
    print("--- scroll_to_end (Wikipedia) ---")
    call("browser_open",
         {"url": "https://en.wikipedia.org/wiki/Hermes"})
    r = call("browser_scroll_to_end",
             {"max_scrolls": 30, "stall_rounds": 3, "pause_s": 1.0})
    expect("Wikipedia reaches end within budget",
           r.get("ok") and r.get("reached_end") is True
           and r.get("scrolled", 99) <= 30, str(r)[:200])
    expect("Wikipedia grew body text while scrolling",
           r.get("body_chars", 0) > 5000, str(r)[:160])

    # --- YouTube: screenshot + locate ---
    print("--- YouTube screenshot + locate ---")
    call("browser_open", {"url": "https://www.youtube.com/"})
    r = call("browser_wait", {"selector": "a[href*=\"/watch?\"]",
                              "timeout_s": 30})
    expect("YouTube feed loads", r.get("ok") and r.get("ready") is True)
    r = call("browser_screenshot", {})
    path = r.get("path", "")
    png_ok = False
    if path and os.path.exists(path):
        with open(path, "rb") as f:
            png_ok = f.read(8) == b"\x89PNG\r\n\x1a\n"
    expect("screenshot saved as a real PNG", r.get("ok") and png_ok, path)
    expect("screenshot dims match a viewport",
           r.get("width", 0) > 400 and r.get("height", 0) > 300,
           str(r)[:160])
    dw, dh = display_size()
    r = call("browser_locate", {"text": "Search"})
    expect("locate 'Search' inside the display",
           r.get("ok") and r.get("in_viewport") is True
           and 0 <= r.get("x", -1) < dw and 0 <= r.get("y", -1) < dh,
           str(r)[:200])
    r = call("browser_locate", {"text": "zz-no-such-element-zz"})
    expect("locate missing element fails honestly", r.get("ok") is False)

    # --- X: replies (the core mining path) ---
    print("--- X replies ---")
    call("browser_open", {"url": "https://x.com/home"})
    r = call("browser_wait", {"selector": "article", "timeout_s": 30})
    if r.get("ready"):
        expect("X feed loads", True)
        r = call("browser_click_post", {"index": 0})
        expect("click_post opens a post", r.get("ok"), str(r)[:200])
        if r.get("ok"):
            r = call("browser_read_replies",
                     {"max_replies": 30, "expand_rounds": 2})
            expect("read_replies ok + at least the main post",
                   r.get("ok") and r.get("total_found", 0) >= 1,
                   str(r)[:200])
            if r.get("ok") and r.get("replies"):
                first = r["replies"][0]
                expect("reply items carry author/text/url/main",
                       set(("author", "text", "url", "main")) <= set(first),
                       str(first)[:200])
                expect("one reply is flagged main",
                       any(it.get("main") for it in r["replies"]))
    else:
        # No feed — acceptable ONLY if the tool says why (a wall).
        w = call("browser_read", {"max_chars": 500})
        expect("X without feed reports a wall honestly",
               w.get("wall") not in (None, "none")
               and bool(w.get("wall_hint")), str(w)[:200])

    # --- Wall detector: deterministic fixture positives ---
    print("--- wall fixtures (local HTTP) ---")
    httpd, port = start_fixture_server()
    base = f"http://127.0.0.1:{port}"
    try:
        r = call("browser_open", {"url": base + "/wall-login.html"})
        expect("fixture login wall -> wall=login",
               r.get("ok") and r.get("wall") == "login", str(r)[:200])
        r = call("browser_open", {"url": base + "/wall-captcha.html"})
        expect("fixture captcha page -> wall=captcha",
               r.get("ok") and r.get("wall") == "captcha", str(r)[:200])
        r = call("browser_open", {"url": base + "/clean.html"})
        expect("fixture clean page -> wall=none",
               r.get("ok") and r.get("wall") == "none", str(r)[:200])
        r = call("browser_wait", {"selector": "article", "timeout_s": 5})
        expect("fixture clean page waits ready (article present)",
               r.get("ok") and r.get("ready") is True)
    finally:
        # Guarded shutdown: plain httpd.shutdown() hung once (the test
        # process sat in Event.wait while the server thread never
        # returned from serve_forever). Give it 3 s, then move on —
        # the daemon thread dies with the process anyway.
        t = threading.Thread(target=httpd.shutdown, daemon=True)
        t.start()
        t.join(timeout=3)
        httpd.server_close()

    # --- Wall consistency on the real X login URL ---
    print("--- wall consistency (x.com/login) ---")
    r = call("browser_open", {"url": "https://x.com/login"})
    wall = r.get("wall")
    w = call("browser_wait", {"selector": "article", "timeout_s": 10})
    expect("x.com/login: wall agrees with content loading",
           (wall == "none") == bool(w.get("ready")),
           f"wall={wall} ready={w.get('ready')}")

    call("browser_done", {})
    proc.stdin.close()
    proc.wait(timeout=60)
    print("LIVE-ENHANCE TEST:", "ALL PASS" if ok else "FAILURES PRESENT")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
