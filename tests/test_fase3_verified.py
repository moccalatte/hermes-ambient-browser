#!/usr/bin/env python3
"""Phase 3 (2026-12-12): verified click/form + locate breaker + lock idle.
Stubbed CDP/human-input; no Chrome. Run: python3 tests/test_fase3_verified.py
"""
import importlib.util, os, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "amb", os.path.join(HERE, "..", "ambient-browser-mcp.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
_d44_path = os.path.join(HERE, "..", "d44_browser_lock.py")
if not os.path.exists(_d44_path):
    _d44_path = os.path.join(HERE, "..", "tools", "d44_browser_lock.py")
spec2 = importlib.util.spec_from_file_location("d44", _d44_path)
d44 = importlib.util.module_from_spec(spec2); spec2.loader.exec_module(d44)

N = 0
def check(name, cond):
    global N; N += 1
    if not cond:
        print(f"FAIL: {name}"); sys.exit(1)
    print(f"ok: {name}")

time.sleep = lambda s: None
m.BASE = m.Path(tempfile.mkdtemp(prefix="amb-f3-"))
m._tidy_tabs = lambda: 0
m._managed_tab = lambda: {"id": "t", "webSocketDebuggerUrl": "ws://x"}
m._managed_url = lambda: "http://127.0.0.1:8791/form"
m._human_ledger = lambda *a: None

SNAP = {"x": 500, "y": 300, "viewport_x": 200, "viewport_y": 150,
        "width": 100, "height": 40, "in_viewport": True,
        "occluded": False, "occluder": "", "visible": True,
        "disabled": False, "tag": "BUTTON", "type": "submit",
        "id": "go", "name": "", "role": "", "aria_label": "",
        "aria_pressed": "", "href": "", "checked": None,
        "matched": "Kirim"}
clicks = []
m._physical_click = lambda x, y, dry: clicks.append((x, y)) or {"ok": True}

# 1. stable target + verify_text present -> clicked+verified+receipt
seq = iter([dict(SNAP), dict(SNAP)])
m._snapshot = lambda ws, s="", t="", scroll=False: next(seq, dict(SNAP))
states = iter([{"url": "u1", "title": "F", "text": "form", "text_sha256": "a"},
               {"url": "u1", "title": "F", "text": "BERHASIL terkirim", "text_sha256": "b"}])
m._page_state = lambda ws: next(states)
r = m.tool_browser_click_verified({"selector": "#go", "verify_text": "BERHASIL"})
check("click_verified: stable+effect verified", r.get("ok") and r.get("clicked") and r.get("verified"))
check("click_verified: physical click at snapshot point", clicks == [(500, 300)])
check("click_verified: receipt written", bool(r.get("evidence_path")) and os.path.exists(r["evidence_path"]))

# 2. moving target (keeps moving) -> refuse, no click
moved = dict(SNAP, x=700, viewport_x=400)
seq = iter([dict(SNAP), moved, dict(SNAP)])
m._snapshot = lambda ws, s="", t="", scroll=False: next(seq, dict(SNAP))
m._page_state = lambda ws: {"url": "u", "title": "", "text": "", "text_sha256": "a"}
clicks.clear()
r = m.tool_browser_click_verified({"selector": "#go"})
check("click_verified: moving target refused", not r.get("ok") and r.get("clicked") is False and "unstable" in r.get("error", ""))
check("click_verified: no physical click on moving target", clicks == [])

# 3. covered target -> refuse, no click
cov = dict(SNAP, occluded=True, occluder="DIV.overlay")
seq = iter([dict(SNAP), cov])
m._snapshot = lambda ws, s="", t="", scroll=False: next(seq, cov)
r = m.tool_browser_click_verified({"selector": "#go", "verify_text": "x1"})
check("click_verified: covered target refused", not r.get("ok") and r.get("clicked") is False and "covered" in r.get("error", ""))
check("click_verified: no physical click through overlay", clicks == [])

# 4. vanished between snapshots -> refuse
seq = iter([dict(SNAP), None])
m._snapshot = lambda ws, s="", t="", scroll=False: next(seq, None)
r = m.tool_browser_click_verified({"selector": "#go", "verify_text": "x2"})
check("click_verified: vanished target refused", not r.get("ok") and r.get("clicked") is False)

# 5. clicked but no observable effect -> verified=false, honest
seq = iter([dict(SNAP), dict(SNAP), dict(SNAP)])
m._snapshot = lambda ws, s="", t="", scroll=False: next(seq, dict(SNAP))
m._page_state = lambda ws: {"url": "u", "title": "", "text": "same", "text_sha256": "a"}
r = m.tool_browser_click_verified({"selector": "#go", "verify_text": "x3"})
check("click_verified: no effect = clicked but NOT verified",
      r.get("clicked") is True and r.get("verified") is False and not r.get("ok"))

# 6. form mismatch -> NOT submitted
field = dict(SNAP, tag="INPUT", type="text", id="nama", matched="")
m._snapshot = lambda ws, s="", t="", scroll=False: dict(field)
m._run_human = lambda argv, dry: {"ok": True}
m._xdotool_key = lambda k: True
m._read_fields = lambda ws, specs: [{"selector": s["selector"], "found": True,
                                     "tag": "INPUT", "type": "text",
                                     "value": "DIUBAH-SERVER", "checked": None,
                                     "selected_text": ""} for s in specs]
clicks.clear()
r = m.tool_browser_form_verified({"fields": [{"selector": "#nama", "value": "Budi"}],
                                  "submit_selector": "#go", "expect_text": "BERHASIL"})
check("form: readback mismatch aborts before submit",
      not r.get("ok") and r.get("submitted") is False and len(r.get("mismatches", [])) == 1)
check("form: only field clicks, no submit click on mismatch", len(clicks) <= 2)

# 7. form match + submit + expect -> verified + receipt, values hashed
m._read_fields = lambda ws, specs: [{"selector": s["selector"], "found": True,
                                     "tag": "INPUT", "type": "text",
                                     "value": "Budi", "checked": None,
                                     "selected_text": ""} for s in specs]
seq = iter([dict(field), dict(SNAP), dict(SNAP)])
m._snapshot = lambda ws, s="", t="", scroll=False: next(seq, dict(SNAP))
states = iter([{"url": "u", "title": "", "text": "form", "text_sha256": "a"},
               {"url": "u", "title": "", "text": "BERHASIL Budi", "text_sha256": "b"}])
m._page_state = lambda ws: next(states)
r = m.tool_browser_form_verified({"fields": [{"selector": "#nama", "value": "Budi"}],
                                  "submit_selector": "#go", "expect_text": "BERHASIL"})
check("form: match+submit+expect verified", r.get("ok") and r.get("submitted") and r.get("verified"))
rec = open(r["evidence_path"]).read()
check("form: receipt hashes values, stores no plaintext", "Budi" not in rec and "value_sha256" in rec)

# 8. locate miss is a read result
m._cdp_eval = lambda ws, expr, timeout=10.0: None
r = m.tool_browser_locate({"text": "hilang"})
check("locate: miss ok=true found=false + recovery hint",
      r.get("ok") is True and r.get("found") is False and "scroll" in r["hint"].lower())

# 9. lock: live MCP holder idle -> takeover; fresh heartbeat -> busy;
#    live non-MCP holder old -> never yanked; pid-safe release/touch.
tmp = tempfile.mkdtemp(prefix="d44-f3-")
lock = os.path.join(tmp, "lock")
ok, info = d44.acquire("mcp", note="t", lock_dir=lock)
check("lock: acquire", ok)
ok2, _ = d44.acquire("mcp", note="t2", lock_dir=lock, idle_stale_s=1800)
check("lock: fresh holder not taken over", not ok2)
old = time.time() - 3600
os.utime(os.path.join(lock, "holder.txt"), (old, old))
ok3, info3 = d44.acquire("mcp", note="t3", lock_dir=lock, idle_stale_s=1800)
check("lock: idle MCP holder taken over", ok3 and info3.get("takeover") is True)
check("lock: touch by wrong pid refused",
      d44.touch("mcp", lock_dir=lock, expect_pid=999999) is False)
check("lock: touch by holder pid ok",
      d44.touch("mcp", lock_dir=lock, expect_pid=os.getpid()) is True)
ok4, info4 = d44.release("mcp", lock_dir=lock, expect_pid=999999)
check("lock: release by wrong pid refused", not ok4 and os.path.isdir(lock))
ok5, _ = d44.release("mcp", lock_dir=lock, expect_pid=os.getpid())
check("lock: release by holder pid ok", ok5 and not os.path.isdir(lock))
ok, _ = d44.acquire("b3", note="manual", lock_dir=lock)
os.utime(os.path.join(lock, "holder.txt"), (old, old))
ok6, _ = d44.acquire("mcp", note="t", lock_dir=lock, idle_stale_s=60)
check("lock: live non-MCP holder never yanked", not ok6)
d44.release("b3", lock_dir=lock)

print(f"\n{N} checks passed")
