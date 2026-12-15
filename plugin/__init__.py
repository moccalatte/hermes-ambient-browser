"""ambient_browser v2 — ambient browser policy + deterministic browser tools.

No markdown, no model choice: the browser rules live in code.

NOTE: in Discord sessions this plugin's TOOLS do not reach the agent —
Hermes' safe worker strips all plugin toolsets by design, so use the MCP
server (`ambient-browser-mcp.py`) instead; it is the same tools over MCP
and the worker connects it itself. This plugin is kept for hosts where
plugin toolsets are loaded (and for its hooks); the MCP server is the
route that works everywhere.

v1 (hooks only) proved routing works (browser_exec -> the persistent Chrome via
BU_CDP_URL) but left the model writing harness code from memory — a weak
model invents imports, misreads X's slow feed as a login wall, and leaves
tabs behind (plugin on_session_end never fired in a live Discord session).

v2 adds DETERMINISTIC TOOLS (PluginContext.register_tool). The model calls
a tool with simple arguments; all browser logic runs in code here:
- browser_open(url): navigate the ONE managed tab (never new_tab per call).
- browser_wait(selector, timeout_s): poll until content appears (X's feed
  needs ~15 s after load; reading instantly returns 0 articles).
- browser_scroll(times): scroll the managed tab, report article count.
- browser_click_post(index): open a feed post's detail page (navigates to
  the post URL — no synthetic click, works on background tabs) + replies.
- browser_read(): title + URL + body text of the managed tab.

Tab hygiene runs inside every tool call: agent-created tabs (recorded in
STATE) are closed except the managed tab; extra about:blank tabs are
closed; your own tabs are NEVER touched (only recorded agent tabs +
blank tabs). Keep-list matches are always spared.

Transport is pure stdlib: urllib for /json/*, a minimal WebSocket client
(socket + struct) for CDP Runtime.evaluate / Page.navigate. The Hermes
interpreter has no websockets/requests packages, so no third-party
imports are used anywhere in this file.

Fail-open everywhere: a broken tool returns {"ok": false, ...}, never
raises into the agent turn.
"""

from __future__ import annotations

import base64
import contextlib
try:
    import fcntl
except ImportError:
    fcntl = None
import hashlib
import json
import logging
import os
import secrets
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
BASE = HOME / ".local" / "share" / "browser-tools"
LOG = BASE / "ambient-browser.log"
STATE_FILE = BASE / "ambient-browser-tab.json"
KEEP_FILE = Path(os.path.expanduser("~/.config/browser-tools/keep-tabs.txt"))
CLEAR_TABS = BASE / "scripts" / "clear-tabs.py"  # H6 (R4-7)
CDP = os.environ.get("BROWSER_CDP_URL", "http://127.0.0.1:9222")

TRIM_THRESHOLD = 10
KEEP_NEWEST = 3

logger = logging.getLogger(__name__)


def _log(msg: str) -> None:
    try:
        BASE.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(LOG, "a") as f:
            f.write(f"{ts} {msg}\n")
    except Exception:
        pass


# ---------------------------------------------------------------- hooks (v1)
def _keep_patterns() -> list[str]:
    pats: list[str] = []
    try:
        if KEEP_FILE.exists():
            for line in KEEP_FILE.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    pats.append(line)
    except Exception:
        pass
    return pats


def _list_pages() -> list[dict]:
    try:
        with urllib.request.urlopen(CDP + "/json/list", timeout=5) as r:
            targets = json.load(r)
        return [t for t in targets if t.get("type") == "page"]
    except Exception as e:
        _log(f"list_pages failed: {e}")
        return []


def _close_target(tid: str) -> bool:
    for method in ("GET", "PUT"):
        req = urllib.request.Request(CDP + "/json/close/" + tid, method=method)
        try:
            urllib.request.urlopen(req, timeout=5).read()
            return True
        except Exception:
            continue
    return False


def _trim_excess_tabs() -> None:
    """Early alarm only — NEVER closes tabs.

    The old trim closed the oldest non-keep tabs past a threshold,
    including unattributed ones that may be the user's own tabs.
    The close rule everywhere is now: only proven dead-owner tabs
    and spare about:blank tabs close (clear-tabs.py); excess tabs
    are reported, not closed.
    """
    try:
        pages = _list_pages()
        if len(pages) > 8:
            _log(f"ALARM tabs={len(pages)} (threshold total>8); "
                 f"not closing unattributed tabs")
    except Exception as e:
        _log(f"trim alarm failed: {e}")


def _close_all_non_keep() -> None:
    try:
        r = subprocess.run(
            [sys.executable, str(CLEAR_TABS)],
            capture_output=True, timeout=30,
        )
        _log(f"session_end clear-tabs rc={r.returncode}")
    except Exception as e:
        _log(f"session_end clear-tabs failed: {e}")


def on_post_tool_call(**kwargs) -> None:
    try:
        tool = str(kwargs.get("tool_name") or kwargs.get("tool") or "")
        hay = tool + " " + json.dumps(kwargs, default=str)[:2000]
        if "browser" not in hay and "computer_use" not in hay:
            return
        _trim_excess_tabs()
    except Exception as e:
        _log(f"post_tool_call failed: {e}")


def on_session_end(**kwargs) -> None:
    try:
        _close_all_non_keep()
    except Exception as e:
        _log(f"on_session_end failed: {e}")


# ------------------------------------------------------- CDP client (stdlib)
class _WS:
    """Minimal WebSocket client: handshake, masked text frames, fragmentation."""

    def __init__(self, url: str, timeout: float = 10.0):
        parsed = urllib.parse.urlparse(url)
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or 80
        self.path = parsed.path or "/"
        if parsed.query:
            self.path += "?" + parsed.query
        self.sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self.sock.settimeout(timeout)
        self.f = self.sock.makefile("rb")
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        req = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.f.read(1)
            if not chunk:
                raise ConnectionError("websocket handshake: no response")
            head += chunk
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError(f"websocket handshake failed: {head[:120]!r}")

    def _read_exact(self, n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = self.f.read(n - len(data))
            if not chunk:
                raise ConnectionError("websocket: connection closed mid-frame")
            data += chunk
        return data

    def send_text(self, payload: str) -> None:
        raw = payload.encode("utf-8")
        mask = secrets.token_bytes(4)
        header = bytearray([0x81])
        n = len(raw)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(raw))
        self.sock.sendall(bytes(header) + masked)

    def recv_text(self) -> str:
        """Return one complete text message, answering pings on the way."""
        parts = []
        while True:
            b1, b2 = self._read_exact(2)
            fin = b1 & 0x80
            op = b1 & 0x0F
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read_exact(8))[0]
            if b2 & 0x80:
                mask = self._read_exact(4)
            else:
                mask = None
            payload = self._read_exact(ln) if ln else b""
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if op == 0x9:  # ping -> pong
                self._send_frame(0xA, payload)
                continue
            if op == 0x8:  # close
                raise ConnectionError("websocket closed by server")
            if op in (0x1, 0x0):
                parts.append(payload)
                if fin:
                    return b"".join(parts).decode("utf-8", "replace")
            # other opcodes ignored

    def _send_frame(self, op: int, payload: bytes) -> None:
        mask = secrets.token_bytes(4)
        header = bytearray([0x80 | op])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass


def _cdp_call(ws_url: str, method: str, params: dict | None = None,
              timeout: float = 15.0):
    """One CDP call on a fresh WS connection; returns result dict or raises."""
    ws = _WS(ws_url, timeout=timeout)
    try:
        ws.send_text(json.dumps({"id": 1, "method": "Runtime.enable"}))
        try:
            ws.recv_text()
        except Exception:
            pass
        ws.send_text(json.dumps(
            {"id": 2, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            msg = json.loads(ws.recv_text())
            if msg.get("id") == 2:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result", {})
        raise TimeoutError(f"CDP {method}: no reply in {timeout}s")
    finally:
        ws.close()


def _cdp_eval(ws_url: str, expression: str, timeout: float = 15.0):
    res = _cdp_call(ws_url, "Runtime.evaluate", {
        "expression": expression,
        "returnByValue": True,
    }, timeout=timeout)
    r = res.get("result", {})
    if r.get("subtype") == "error":
        # Safe formatting: str() FIRST, then slice. Slicing the dict itself
        # raises KeyError: slice(None, 200, None) and masks the real error.
        desc = r.get("description") or str(r)
        raise RuntimeError(f"JS eval failed: {str(desc)[:200]}")
    if r.get("type") == "undefined":
        # Fire-and-forget statements (scrollBy, history.back) legitimately
        # return undefined — that is success, not an error.
        return None
    return r.get("value")


def _new_tab(url: str = "about:blank") -> dict:
    req = urllib.request.Request(
        CDP + "/json/new?" + urllib.parse.quote(url, safe=":/"), method="PUT")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)
    except urllib.error.HTTPError:
        req = urllib.request.Request(CDP + "/json/new?" + urllib.parse.quote(url, safe=":/"))
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)


# ------------------------------------------------------------- managed tab
def _state_corrupt() -> bool:
    """STATE exists but is not a parseable dict: never overwrite it."""
    try:
        if not STATE_FILE.exists():
            return False
        return not isinstance(json.loads(STATE_FILE.read_text()), dict)
    except Exception:
        return True


@contextlib.contextmanager
def _state_lock():
    """Same flock the MCP server uses for STATE read/modify/write."""
    BASE.mkdir(parents=True, exist_ok=True)
    fd = os.open(BASE / "ambient-browser-tab.lock",
                 os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        os.close(fd)


def _load_state() -> dict:
    try:
        if STATE_FILE.exists():
            return json.loads(STATE_FILE.read_text())
    except Exception:
        pass
    return {"managed": None, "created": [], "tabs": {}, "seen": {}}


def _save_state(state: dict) -> None:
    try:
        if _state_corrupt():
            _log("STATE corrupt — refusing to overwrite the registry")
            return
        BASE.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(STATE_FILE)
    except Exception:
        pass


def _record_attribution(state: dict, tid, url: str, source: str) -> None:
    """Full attribution, written before navigation (tab is blank)."""
    if not tid:
        return
    attribution = state.setdefault("attribution", {})
    if tid not in attribution:
        attribution[tid] = {
            "pid": str(os.getpid()),
            "session": (os.environ.get("HERMES_SESSION_ID")
                        or os.environ.get("AMBIENT_BROWSER_SESSION")
                        or str(os.getpid())),
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "url": url or "about:blank",
            "source": source,
        }


def _pid_alive(pid) -> bool:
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


def _managed_tab() -> dict:
    """The agent's ONE tab: reuse it across calls, create it if missing.

    Creation records full attribution (tabs/seen/attribution) under
    the shared state lock BEFORE any navigation, so the tab is
    never observable without an owner.
    """
    with _state_lock():
        state = _load_state()
        pages = _list_pages()
        by_id = {t.get("id"): t for t in pages}
        mid = state.get("managed")
        if mid and mid in by_id:
            return by_id[mid]
        if _state_corrupt():
            raise RuntimeError(
                "tab registry STATE is corrupt; refusing to create "
                "an unattributed tab")
        tab = _new_tab("about:blank")
        tid = tab.get("id")
        pid = str(os.getpid())
        state["managed"] = tid
        state.setdefault("created", [])
        if tid not in state["created"]:
            state["created"].append(tid)
        state.setdefault("tabs", {})[pid] = tid
        state.setdefault("seen", {})[tid] = pid
        _record_attribution(state, tid, "about:blank", "plugin-managed-tab")
        _save_state(state)
        return tab


def _tidy_tabs() -> int:
    """Close only proven dead-owner tabs + spare about:blank tabs.

    Same close rule as clear-tabs.py: keep-list, the managed tab,
    live-owner tabs, the last tab, and unattributed tabs (which may
    be the user's) are never closed. Registry records are pruned
    only for tabs already gone from CDP; attribution for a live tab
    is never dropped, even when its owner pid is dead.
    """
    try:
        with _state_lock():
            if _state_corrupt():
                _log("tidy skipped: STATE corrupt (fail-safe, close 0)")
                return 0
            state = _load_state()
            managed = state.get("managed")
            created = set(state.get("created") or [])
            pats = _keep_patterns()
            pages = _list_pages()
            live = {t.get("id") for t in pages}
            owner_of = {}
            for pid, tid in (state.get("tabs") or {}).items():
                owner_of[tid] = pid
            for tid, pid in (state.get("seen") or {}).items():
                owner_of.setdefault(tid, pid)
            for tid, rec in (state.get("attribution") or {}).items():
                if isinstance(rec, dict):
                    owner_of.setdefault(tid, rec.get("pid"))
            live_owned = {tid for tid, pid in owner_of.items()
                          if _pid_alive(pid)}
            closed = 0
            for t in pages:
                tid = t.get("id")
                url = t.get("url", "")
                if tid == managed or tid in live_owned:
                    continue
                if url.startswith("chrome://newtab"):
                    continue
                if any(p in url for p in pats):
                    continue
                owner = owner_of.get(tid)
                is_dead_owner = owner is not None and not _pid_alive(owner)
                # Same as clear-tabs.py: a blank tab closes while
                # it is not the last page tab (guard below).
                is_spare_blank = url == "about:blank"
                if (is_dead_owner or is_spare_blank) \
                        and len(pages) - closed > 1:
                    if _close_target(tid):
                        closed += 1
                        live.discard(tid)
            # Prune ONLY records whose tab is gone from CDP.
            state["created"] = [i for i in created if i in live]
            if managed and managed in live \
                    and managed not in state["created"]:
                state["created"].append(managed)
            state["tabs"] = {p: t for p, t in
                             (state.get("tabs") or {}).items()
                             if t in live}
            state["seen"] = {t: p for t, p in
                             (state.get("seen") or {}).items()
                             if t in live}
            state["attribution"] = {
                t: r for t, r in (state.get("attribution") or {}).items()
                if t in live}
            _save_state(state)
            return closed
    except Exception as e:
        _log(f"tidy failed: {e}")
        return 0


def _navigate_and_wait(tab: dict, url: str, wait_s: float = 8.0) -> dict:
    ws_url = tab.get("webSocketDebuggerUrl")
    _cdp_call(ws_url, "Page.navigate", {"url": url}, timeout=15.0)
    deadline = time.time() + wait_s
    title = ""
    while time.time() < deadline:
        time.sleep(1.0)
        try:
            rs = _cdp_eval(ws_url, "document.readyState", timeout=5.0)
            title = _cdp_eval(ws_url, "document.title", timeout=5.0) or ""
            if rs == "complete":
                break
        except Exception:
            pass
    return {"url": url, "title": title}


# ------------------------------------------------------------------- tools
def _ok(**fields) -> str:
    out = {"ok": True}
    out.update(fields)
    return json.dumps(out, ensure_ascii=False)


def _fail(error: str) -> str:
    return json.dumps({"ok": False, "error": str(error)[:500]}, ensure_ascii=False)


def tool_browser_open(args: dict, **kw) -> str:
    """Open a URL in the managed tab. args: {url}."""
    try:
        url = (args or {}).get("url", "")
        if not url.startswith(("http://", "https://")):
            return _fail("browser_open needs a full http(s) URL")
        _tidy_tabs()
        tab = _managed_tab()
        info = _navigate_and_wait(tab, url)
        return _ok(url=info["url"], title=info.get("title", ""),
                   note="Opened in the agent's managed tab (the persistent Chrome).")
    except Exception as e:
        return _fail(f"browser_open: {e}")


def tool_browser_wait(args: dict, **kw) -> str:
    """Poll until a selector matches. args: {selector?, timeout_s?}."""
    try:
        a = args or {}
        selector = a.get("selector") or "article"
        timeout = float(a.get("timeout_s") or 30)
        timeout = max(5.0, min(timeout, 60.0))
        _tidy_tabs()
        tab = _managed_tab()
        ws_url = tab.get("webSocketDebuggerUrl")
        expr = f"document.querySelectorAll({json.dumps(selector)}).length"
        deadline = time.time() + timeout
        count = 0
        while time.time() < deadline:
            try:
                count = int(_cdp_eval(ws_url, expr, timeout=5.0) or 0)
            except Exception:
                count = 0
            if count > 0:
                break
            time.sleep(1.0)
        return _ok(selector=selector, count=count,
                   waited_s=round(timeout - max(0.0, deadline - time.time()), 1),
                   ready=count > 0)
    except Exception as e:
        return _fail(f"browser_wait: {e}")


def tool_browser_scroll(args: dict, **kw) -> str:
    """Scroll the managed tab. args: {times?, pause_s?}."""
    try:
        a = args or {}
        times = int(a.get("times") or 1)
        times = max(1, min(times, 10))
        pause = float(a.get("pause_s") or 1.5)
        pause = max(0.5, min(pause, 5.0))
        _tidy_tabs()
        tab = _managed_tab()
        ws_url = tab.get("webSocketDebuggerUrl")
        for _ in range(times):
            _cdp_eval(ws_url, "window.scrollBy(0, window.innerHeight)", timeout=5.0)
            time.sleep(pause)
        count = _cdp_eval(ws_url, "document.querySelectorAll('article, div[role=\"article\"]').length", timeout=5.0)
        body_len = _cdp_eval(ws_url, "document.body ? document.body.innerText.length : 0", timeout=5.0)
        return _ok(scrolled=times, articles=int(count or 0), body_chars=int(body_len or 0))
    except Exception as e:
        return _fail(f"browser_scroll: {e}")


def tool_browser_click_post(args: dict, **kw) -> str:
    """Open a feed post's detail page. args: {index?} (0 = first post)."""
    try:
        a = args or {}
        index = int(a.get("index") or 0)
        index = max(0, index)
        _tidy_tabs()
        tab = _managed_tab()
        ws_url = tab.get("webSocketDebuggerUrl")
        links = _cdp_eval(ws_url, """(() => {
          // Post/video links across platforms: X /status/, Threads /post/,
          // YouTube /watch? + /shorts/, Facebook /posts/, Reddit /comments/.
          const SEL = 'a[href*="/status/"], a[href*="/post/"], a[href*="/watch?"], a[href*="/shorts/"], a[href*="/posts/"], a[href*="/comments/"]';
          const arts = [...document.querySelectorAll('article')];
          let links = arts.map(a => {
            const l = a.querySelector(SEL);
            return l ? l.href : null;
          }).filter(Boolean);
          if (!links.length) {
            // Feeds whose items are not <article> elements (Threads, Facebook,
            // YouTube): fall back to every post link in the document, deduped.
            links = [...document.querySelectorAll(SEL)].map(a => a.href);
          }
          return [...new Set(links)];
        })()""", timeout=10.0) or []
        if not links:
            return _fail("browser_click_post: no post links found on this page (feed may still be loading — call browser_wait first)")
        if index >= len(links):
            return _fail(f"browser_click_post: index {index} out of range ({len(links)} posts found)")
        url = links[index]
        info = _navigate_and_wait(tab, url, wait_s=8.0)
        time.sleep(2.0)
        text = _cdp_eval(ws_url, "document.body ? document.body.innerText.slice(0, 6000) : ''", timeout=10.0) or ""
        return _ok(url=url, title=info.get("title", ""), text=text)
    except Exception as e:
        return _fail(f"browser_click_post: {e}")


def tool_browser_read(args: dict, **kw) -> str:
    """Read the managed tab. args: {max_chars?}."""
    try:
        a = args or {}
        max_chars = int(a.get("max_chars") or 4000)
        max_chars = max(500, min(max_chars, 20000))
        _tidy_tabs()
        tab = _managed_tab()
        ws_url = tab.get("webSocketDebuggerUrl")
        url = _cdp_eval(ws_url, "window.location.href", timeout=5.0) or ""
        title = _cdp_eval(ws_url, "document.title", timeout=5.0) or ""
        text = _cdp_eval(ws_url, "document.body ? document.body.innerText : ''", timeout=10.0) or ""
        return _ok(url=url, title=title, text=text[:max_chars])
    except Exception as e:
        return _fail(f"browser_read: {e}")


def tool_browser_click(args: dict, **kw) -> str:
    """Click something on the page by its visible text. args: {text}."""
    try:
        a = args or {}
        text = (a.get("text") or "").strip()
        if not text:
            return _fail("browser_click needs the visible text of what to click, e.g. 'Show more'")
        _tidy_tabs()
        tab = _managed_tab()
        ws_url = tab.get("webSocketDebuggerUrl")
        clicked = _cdp_eval(ws_url, """(() => {
          const needle = %s.toLowerCase();
          const els = [...document.querySelectorAll('button, a, [role="button"]')];
          // Icon buttons have no visible text — match aria-label / title too
          // (e.g. Gemini's send button is an icon with aria-label "Kirim pesan").
          const el = els.find(e => {
            const hay = ((e.innerText || e.textContent || '') + ' ' + (e.getAttribute('aria-label') || '') + ' ' + (e.getAttribute('title') || '')).toLowerCase();
            return hay.includes(needle);
          });
          if (!el) return null;
          // A click on a disabled button is a silent no-op in browsers —
          // report it honestly instead of claiming success.
          if (el.disabled || el.getAttribute('aria-disabled') === 'true') return 'DISABLED';
          el.click();
          return ((el.innerText || el.textContent || '') || el.getAttribute('aria-label') || '').trim().slice(0, 120);
        })()""" % json.dumps(text), timeout=10.0)
        if not clicked:
            return _fail(f"browser_click: nothing on the page says '{text}'")
        if clicked == "DISABLED":
            return _fail(f"browser_click: '{text}' is disabled on this page right now (e.g. a send button with an empty prompt box) — fill the field first, or use another way to submit")
        time.sleep(1.5)
        url = _cdp_eval(ws_url, "window.location.href", timeout=5.0) or ""
        return _ok(clicked=clicked, url=url)
    except Exception as e:
        return _fail(f"browser_click: {e}")


def tool_browser_type(args: dict, **kw) -> str:
    """Type into a text field (search box, chat prompt). args: {text, selector?, submit?}."""
    try:
        a = args or {}
        text = (a.get("text") or "").strip()
        if not text:
            return _fail("browser_type needs text to type, e.g. a Gemini prompt or a search query")
        selector = (a.get("selector") or "").strip()
        submit = bool(a.get("submit"))
        _tidy_tabs()
        tab = _managed_tab()
        ws_url = tab.get("webSocketDebuggerUrl")
        found = _cdp_eval(ws_url, """(() => {
          const sel = %s;
          let el = sel ? document.querySelector(sel) : null;
          if (!el) {
            const cands = [...document.querySelectorAll('textarea, input[type="text"], input[type="search"], input:not([type]), [contenteditable="true"]')];
            el = cands.find(e => {
              const r = e.getBoundingClientRect();
              const vis = r.width > 20 && r.height > 10 && getComputedStyle(e).visibility !== 'hidden';
              return vis && !e.disabled && !e.readOnly;
            }) || null;
          }
          if (!el) return null;
          el.focus();
          el.scrollIntoView({block: 'center'});
          return {tag: el.tagName, type: el.getAttribute('type') || '', placeholder: el.getAttribute('placeholder') || el.getAttribute('aria-label') || ''};
        })()""" % json.dumps(selector), timeout=10.0)
        if not found:
            return _fail("browser_type: no text field found on this page (pass selector to target one)")
        _cdp_call(ws_url, "Input.insertText", {"text": text}, timeout=10.0)
        time.sleep(1.0)
        if submit:
            for typ in ("keyDown", "keyUp"):
                _cdp_call(ws_url, "Input.dispatchKeyEvent", {
                    "type": typ, "key": "Enter", "code": "Enter",
                    "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13,
                }, timeout=5.0)
            time.sleep(3.0)
        url = _cdp_eval(ws_url, "window.location.href", timeout=5.0) or ""
        title = _cdp_eval(ws_url, "document.title", timeout=5.0) or ""
        return _ok(typed=text[:120], field=found, submitted=submit, url=url, title=title)
    except Exception as e:
        return _fail(f"browser_type: {e}")


def tool_browser_back(args: dict, **kw) -> str:
    """Go back one page in the managed tab. args: {}."""
    try:
        _tidy_tabs()
        tab = _managed_tab()
        ws_url = tab.get("webSocketDebuggerUrl")
        _cdp_eval(ws_url, "window.history.back()", timeout=5.0)
        time.sleep(2.0)
        url = _cdp_eval(ws_url, "window.location.href", timeout=5.0) or ""
        title = _cdp_eval(ws_url, "document.title", timeout=5.0) or ""
        return _ok(url=url, title=title)
    except Exception as e:
        return _fail(f"browser_back: {e}")


_TOOLS = [
    ("browser_open", tool_browser_open, {
        "name": "browser_open",
        "description": "Open a web page in the agent's ONE managed browser tab (the persistent Chrome, already logged in). Use this to open X, Threads, or any page — do NOT use browser_exec or open new tabs yourself. Arguments: url (full https URL, required). Returns the page title and URL after load.",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "Full https URL to open, e.g. https://x.com/home"},
        }, "required": ["url"]},
    }),
    ("browser_wait", tool_browser_wait, {
        "name": "browser_wait",
        "description": "Wait until page content appears in the managed tab. Feeds like X load their posts seconds AFTER the page loads, so ALWAYS call this after browser_open before reading or clicking — otherwise you will see an empty page and wrongly conclude there is a login wall. Arguments: selector (CSS selector, default 'article'), timeout_s (default 30). On Threads the feed items are NOT <article> elements — wait on 'a[href*=\"/post/\"]' there instead. On YouTube wait on 'a[href*=\"/watch?\"]'; on Facebook on 'div[role=\"article\"]'. Returns how many matches were found.",
        "parameters": {"type": "object", "properties": {
            "selector": {"type": "string", "description": "CSS selector to wait for, e.g. 'article'"},
            "timeout_s": {"type": "number", "description": "Max seconds to wait (default 30)"},
        }, "required": []},
    }),
    ("browser_scroll", tool_browser_scroll, {
        "name": "browser_scroll",
        "description": "Scroll the managed browser tab down to load more feed posts. Arguments: times (how many viewport scrolls, default 1), pause_s (pause between scrolls, default 1.5). Returns the number of posts (articles) now on the page.",
        "parameters": {"type": "object", "properties": {
            "times": {"type": "integer", "description": "Number of viewport scrolls"},
            "pause_s": {"type": "number", "description": "Seconds to pause between scrolls"},
        }, "required": []},
    }),
    ("browser_click_post", tool_browser_click_post, {
        "name": "browser_click_post",
        "description": "Open one post from the feed in detail (with its replies). Works on X (/status/), Threads (/post/), YouTube (/watch?, /shorts/), Facebook (/posts/), Reddit (/comments/). Use after browser_open + browser_wait. Arguments: index (0 = first post on the page, 1 = second, default 0). Returns the post URL, title, and full text including replies. Do NOT click with browser_exec JS or computer_use — use this tool.",
        "parameters": {"type": "object", "properties": {
            "index": {"type": "integer", "description": "Which post to open, 0 = first"},
        }, "required": []},
    }),
    ("browser_read", tool_browser_read, {
        "name": "browser_read",
        "description": "Read the current page in the managed browser tab: URL, title, and body text. Use after browser_open/browser_wait/browser_scroll to see what is on the page. Arguments: max_chars (default 4000).",
        "parameters": {"type": "object", "properties": {
            "max_chars": {"type": "integer", "description": "Max characters of body text to return"},
        }, "required": []},
    }),
    ("browser_click", tool_browser_click, {
        "name": "browser_click",
        "description": "Click a button or link on the current page by its visible text — e.g. 'Show more', 'Show more replies', 'Following'. Icon buttons with no visible text are matched by their aria-label or title instead (e.g. Gemini's send button, aria-label 'Kirim pesan'). Use this for buttons and menus; do NOT use browser_exec JS or computer_use to click. Arguments: text (the visible words — or the button's aria-label — on what to click, required). Returns what was clicked and the new URL.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "Visible text of the button or link to click"},
        }, "required": ["text"]},
    }),
    ("browser_type", tool_browser_type, {
        "name": "browser_type",
        "description": "Type text into a text field on the current page — a search box, a chat prompt (Gemini), a comment box. Use after browser_open. If selector is omitted, types into the first visible text field. Set submit=true to press Enter afterwards (sends a Gemini prompt / submits a Google search). After submit=true on a chat prompt, the answer takes several seconds — call browser_read again after a short wait; do NOT conclude it failed from the first read. Do NOT use browser_exec or computer_use to type. Arguments: text (required), selector (optional), submit (optional, default false). Returns what was typed and the page URL/title.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "Text to type, e.g. a Gemini prompt or a Google search query"},
            "selector": {"type": "string", "description": "Optional CSS selector for the field, e.g. 'textarea[name=\"q\"]'"},
            "submit": {"type": "boolean", "description": "Press Enter after typing (default false)"},
        }, "required": ["text"]},
    }),
    ("browser_back", tool_browser_back, {
        "name": "browser_back",
        "description": "Go back one page in the managed browser tab — use after browser_click_post to return to the feed. Takes no arguments.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    }),
]


def register(ctx) -> None:
    ctx.register_hook("post_tool_call", on_post_tool_call)
    ctx.register_hook("on_session_end", on_session_end)
    for name, handler, schema in _TOOLS:
        try:
            ctx.register_tool(name=name, toolset="ambient_browser",
                              handler=handler, schema=schema,
                              description=schema["description"])
        except Exception as e:
            _log(f"register_tool {name} failed: {e}")
    _log("ambient_browser plugin registered (hooks + 8 browser tools)")
