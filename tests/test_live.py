#!/usr/bin/env python3
"""Live test of the ambient-browser MCP server: 8 tools, 4 surfaces (YouTube, Facebook, Gemini, Google).

- YouTube: open -> wait a[href*="/watch?"] -> click_post 0 -> read
- Facebook: open -> wait div[role="article"] -> click_post 0 -> read
- Gemini: open gemini.google.com -> browser_type prompt submit -> read
- Google: open google.com -> browser_type query submit -> read
Prints each raw result (ok true/false) — exit 0 only if ALL pass.
"""
import json
import os
import subprocess
import sys

SERVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ambient-browser-mcp.py")


def send(proc, rid, name, args):
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid,
                                 "method": "tools/call",
                                 "params": {"name": name,
                                            "arguments": args}}) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    res = json.loads(line)
    text = res["result"]["content"][0]["text"]
    out = json.loads(text)
    print(f"[{name} {args}] -> ok={out.get('ok')} "
          f"{str(out)[:280]}")
    return out


def main():
    proc = subprocess.Popen(
        [sys.executable, SERVER],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True)
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1,
                                 "method": "initialize",
                                 "params": {"protocolVersion": "2024-11-05",
                                            "capabilities": {},
                                            "clientInfo": {"name": "v21test",
                                                           "version": "0"}}}) + "\n")
    proc.stdin.flush()
    proc.stdout.readline()
    proc.stdin.write(json.dumps({"jsonrpc": "2.0",
                                 "method": "notifications/initialized"}) + "\n")
    proc.stdin.flush()
    ok = True
    rid = 2

    def call(name, args):
        nonlocal rid, ok
        r = send(proc, rid, name, args)
        rid += 1
        ok &= r.get("ok") is True
        return r

    # --- YouTube ---
    print("--- YouTube ---")
    call("browser_open", {"url": "https://www.youtube.com/"})
    call("browser_wait", {"selector": "a[href*=\"/watch?\"]",
                          "timeout_s": 30})
    call("browser_click_post", {"index": 0})
    call("browser_read", {"max_chars": 800})

    # --- Facebook ---
    print("--- Facebook ---")
    call("browser_open", {"url": "https://www.facebook.com/"})
    call("browser_wait", {"selector": "div[role=\"article\"]",
                          "timeout_s": 30})
    call("browser_read", {"max_chars": 800})
    call("browser_click_post", {"index": 0})

    # --- Gemini ---
    print("--- Gemini ---")
    call("browser_open", {"url": "https://gemini.google.com/"})
    call("browser_wait", {"selector": "textarea, [contenteditable=\"true\"]",
                          "timeout_s": 30})
    call("browser_type", {"text": "Jelaskan dalam satu kalimat: apa itu fotosintesis?",
                          "submit": True})
    call("browser_read", {"max_chars": 1200})

    # --- Google search ---
    print("--- Google ---")
    call("browser_open", {"url": "https://www.google.com/"})
    call("browser_type", {"text": "Hermes agent framework",
                          "submit": True})
    call("browser_read", {"max_chars": 800})

    proc.stdin.close()
    proc.wait(timeout=30)
    print("V2.1 TEST:", "ALL PASS" if ok else "FAILURES PRESENT")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
