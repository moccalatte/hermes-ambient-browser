#!/usr/bin/env python3
"""ambient-browser MCP server (stdio) — deterministic browser tools for Hermes agents.

Why MCP and not a plugin: Discord sessions run in Hermes' safe worker, and
the safe worker strips ALL plugin toolsets by design (session_policy.py:
"Plugin toolsets are user customizations; the safe worker never imports
them"). Plugin tools register fine on the host but never reach the agent.
MCP servers ARE connected by the worker itself (discover_profile_mcp), so
an MCP server is the sanctioned way to give agents deterministic tools.

Tools (all deterministic, one managed tab in the persistent Chrome via CDP :9222):
- browser_open(url): navigate the ONE managed tab (never new_tab per call).
- browser_wait(selector, timeout_s): poll until content appears (X's feed
  needs ~15 s after load; reading instantly returns 0 articles).
- browser_scroll(times): scroll the managed tab, report article count.
- browser_click_post(index): open a feed post's detail page (navigates to
  the post URL — no synthetic click, works on background tabs) + replies.
- browser_read(): title + URL + body text of the managed tab.
- browser_click(text): click a button/link by its visible text.
- browser_back(): go back one page in the managed tab.
- browser_list_tabs(): read-only list of open page tabs.
- browser_done(): close own created tabs + restore the managed tab.

Tab hygiene runs inside every tool call: agent-created tabs (recorded in
STATE) are closed except the managed tab; extra about:blank tabs are
closed; your own tabs are NEVER touched. Keep-list matches are spared.

Tab hygiene v1.1.0 (28 Nov 2026): the managed tab itself was NEVER closed or
restored — after every session it sat on the last URL the agent left,
and when the model never called the MCP at all (e.g. it looped on the
raw browser tool instead) nothing cleaned up either. So now:
- first navigation in a process snapshots the tab list + the managed
  tab's pre-use URL (restore point) into ambient-browser-hygiene.json;
- every tool call records the managed tab's current URL (last_agent_url);
- on process exit (stdin closed = end of this server's use) the server
  restores the managed tab to its restore point — BUT ONLY if the tab
  still shows last_agent_url, i.e. the user has not touched it since (if the user
  navigated it, we leave it alone);
- new tools browser_list_tabs (read-only tab list) and browser_done
  (explicit end-of-use: close own created tabs + restore, callable by
  the model AND mirrored by the on_session_end cleanup hook).
The managed tab itself is never closed (closing Chrome's last page tab
quits Chrome — see clear-tabs.py, 2026-11-14), the user's tabs are never
closed (only ids this server created), and keep-list matches are spared.

Transport is pure stdlib: urllib for /json/*, a minimal WebSocket client
(socket + struct) for CDP Runtime.evaluate / Page.navigate, and newline-
delimited JSON-RPC 2.0 over stdio for MCP. No third-party imports.

Protocol: initialize -> tools/list -> tools/call. Logging goes to stderr
and to ambient-browser-mcp.log; stdout carries ONLY protocol messages.
"""
from __future__ import annotations

import base64
import contextlib
import re
try:
    import fcntl  # Unix-only; on Windows the state lock below becomes a no-op
except ImportError:  # pragma: no cover - Windows
    fcntl = None
import hashlib
import json
import os
import secrets
import socket
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
BASE = HOME / ".local" / "share" / "browser-tools"
LOG = BASE / "ambient-browser-mcp.log"
STATE_FILE = BASE / "ambient-browser-tab.json"
HYGIENE_FILE = BASE / "ambient-browser-hygiene.json"
KEEP_FILE = Path.home() / ".config" / "browser-tools" / "keep-tabs.txt"
CDP = os.environ.get("BROWSER_CDP_URL", "http://127.0.0.1:9222")
VERSION = "1.1.1"

# Ronde 5 (S8/Threads, 28 Nov 2026): semua tool MCP bersifat deferred —
# hanya bisa dipanggil lewat bridge `tool_call`. Panggilan LANGSUNG
# dengan nama mcp__ambient_browser__... dijawab Hermes "does not exist"
# (terbukti ronde 4: s8b/threads-a gagal total karenanya). tool_search
# mengiklankan nama lengkap tool MCP sehingga model terpancing memanggil
# langsung. Prefix ini ditambahkan ke SEMUA deskripsi di tools/list agar
# model memilih bridge sejak awal. Perubahan deskripsi saja (tanpa ubah
# perilaku tool) — aktif SETELAH proses MCP di-respawn (restart gateway
# oleh koordinator); proses MCP yang sedang jalan tetap memakai v1.1.0.
VIA_TOOL_CALL = (
    "[CALL ONLY VIA tool_call — never call mcp__ambient_browser__... "
    "directly; a direct call fails with 'does not exist'. Call tool_call "
    "with calls=[{\"name\": \"mcp__ambient_browser__<tool>\", "
    "\"arguments\": {...}}].] "
)

KNOWN_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")


def _log(msg: str) -> None:
    try:
        BASE.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(LOG, "a") as f:
            f.write(f"{ts} {msg}\n")
    except Exception:
        pass
    try:
        print(f"ambient-browser-mcp: {msg}", file=sys.stderr, flush=True)
    except Exception:
        pass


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
@contextlib.contextmanager
def _state_lock():
    """Exclusive lock for state-file read/modify/write.

    Several server processes can exist at once (the worker spawns one per
    session/turn); without this, two processes could both create a managed
    tab or both close the same tabs.
    """
    BASE.mkdir(parents=True, exist_ok=True)
    fd = os.open(BASE / "ambient-browser-tab.lock", os.O_CREAT | os.O_RDWR, 0o600)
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
    return {"managed": None, "created": []}


def _save_state(state: dict) -> None:
    try:
        BASE.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(state))
    except Exception:
        pass


def _managed_tab() -> dict:
    """The agent's ONE tab: reuse it across calls, create it if missing."""
    with _state_lock():
        state = _load_state()
        pages = _list_pages()
        by_id = {t.get("id"): t for t in pages}
        mid = state.get("managed")
        if mid and mid in by_id:
            return by_id[mid]
        tab = _new_tab("about:blank")
        state["managed"] = tab.get("id")
        state.setdefault("created", [])
        if tab.get("id") not in state["created"]:
            state["created"].append(tab.get("id"))
        _save_state(state)
        return tab


def _tidy_tabs() -> int:
    """Close agent-created tabs except the managed one + spare blanks.

    Never touches your own tabs: only ids recorded in STATE (created by
    these tools) and surplus about:blank tabs. Keep-list matches spared.
    """
    try:
        with _state_lock():
            state = _load_state()
            managed = state.get("managed")
            created = set(state.get("created") or [])
            pats = _keep_patterns()
            pages = _list_pages()
            live = {t.get("id") for t in pages}
            closed = 0
            blanks = [t for t in pages if t.get("url") in ("about:blank", "chrome://newtab/")]
            for t in pages:
                tid = t.get("id")
                url = t.get("url", "")
                if tid == managed:
                    continue
                if any(p in url for p in pats):
                    continue
                is_agent = tid in created
                is_spare_blank = url in ("about:blank", "chrome://newtab/") and len(blanks) - closed > 1
                if is_agent or is_spare_blank:
                    if _close_target(tid):
                        closed += 1
            state["created"] = [i for i in created if i in live and i != managed]
            if managed and managed in live and managed not in state["created"]:
                state["created"].append(managed)
            _save_state(state)
            return closed
    except Exception as e:
        _log(f"tidy failed: {e}")
        return 0


# ------------------------------------------------------- tab hygiene v1.1.0
# Per-process use record (in memory; the shared HYGIENE_FILE is the audit
# trail + the handoff to the on_session_end cleanup hook).
_PROC = {
    "snapshot_taken": False,
    "restore_url": None,      # managed tab URL before this process's first navigation
    "restore_title": None,
    "navigated": False,       # this process navigated the managed tab at all
    "created_here": [],       # tab ids this process created (usually just managed)
}


def _load_hygiene() -> dict:
    try:
        if HYGIENE_FILE.exists():
            return json.loads(HYGIENE_FILE.read_text())
    except Exception:
        pass
    return {}


def _save_hygiene(rec: dict) -> None:
    try:
        BASE.mkdir(parents=True, exist_ok=True)
        HYGIENE_FILE.write_text(json.dumps(rec))
    except Exception:
        pass


def _managed_url_from_list(pages: list[dict], managed_id: str | None) -> str | None:
    for t in pages:
        if t.get("id") == managed_id:
            return t.get("url") or None
    return None


def _snapshot_tabs() -> dict:
    """First navigation in this process: record the pre-use tab list.

    Idempotent per process. Never closes anything. Returns the record
    (also persisted to HYGIENE_FILE for the cleanup hook + audit).
    """
    if _PROC["snapshot_taken"]:
        return _load_hygiene()
    _PROC["snapshot_taken"] = True
    try:
        with _state_lock():
            state = _load_state()
            pages = _list_pages()
            managed = state.get("managed")
            restore_url = _managed_url_from_list(pages, managed)
            rec = {
                "taken_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "pid": os.getpid(),
                "managed": managed,
                "restore_url": restore_url,
                "restore_title": next(
                    (t.get("title", "") for t in pages if t.get("id") == managed), ""),
                "tabs_before": [
                    {"id": t.get("id"), "url": t.get("url", ""), "title": t.get("title", "")}
                    for t in pages
                ],
                "created_by_agent": list(state.get("created") or []),
                "last_agent_url": restore_url,
                "last_agent_at": None,
                "consumed_at": None,
            }
            _save_hygiene(rec)
        _PROC["restore_url"] = restore_url
        _PROC["restore_title"] = rec["restore_title"]
        _log(f"hygiene snapshot {len(rec['tabs_before'])} tabs "
             f"managed={managed} restore_url={restore_url!r}")
        return rec
    except Exception as e:
        _log(f"hygiene snapshot failed: {e}")
        return {}


def _note_current_url() -> None:
    """After a tool call: record what URL NAO last left the managed tab on.

    Best-effort, one /json/list GET. This is the user-intervened guard:
    restore only runs while the tab still shows last_agent_url.
    """
    try:
        with _state_lock():
            state = _load_state()
            pages = _list_pages()
            url = _managed_url_from_list(pages, state.get("managed"))
            if url:
                rec = _load_hygiene()
                rec["last_agent_url"] = url
                rec["last_agent_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                rec["last_pid"] = os.getpid()
                _save_hygiene(rec)
    except Exception:
        pass


def _decide_restore(current_url: str | None, last_agent_url: str | None,
                    restore_url: str | None) -> str | None:
    """Pure restore decision. Returns the URL to navigate back to, or None.

    - No restore point -> None (nothing to restore to).
    - Tab already at the restore point -> None (nothing to do).
    - Tab no longer shows last_agent_url -> None: the user (or another agent)
      navigated it after the agent — touching it would yank a tab the user is using.
    - Otherwise -> restore_url.
    """
    if not restore_url:
        return None
    if current_url == restore_url:
        return None
    if last_agent_url is not None and current_url != last_agent_url:
        return None
    return restore_url


def _restore_on_exit() -> dict:
    """End of this server process (stdin closed): close own tabs + restore.

    Only runs if this process actually navigated. Never closes the managed
    tab itself, never closes the user's tabs (only ids in created_here / the
    shared created list), never closes a keep-list match, and never closes
    the last remaining page tab (Chrome quits — clear-tabs.py, 2026-11-14).
    Returns a summary dict; everything is logged.
    """
    out = {"restored": None, "closed": [], "skipped": None}
    if not _PROC["navigated"]:
        return out
    try:
        with _state_lock():
            state = _load_state()
            managed = state.get("managed")
            pats = _keep_patterns()
            pages = _list_pages()
            live = {t.get("id"): t for t in pages}
            current_url = _managed_url_from_list(pages, managed)
            rec = _load_hygiene()
            last_agent = rec.get("last_agent_url")
            restore_url = _PROC["restore_url"] or rec.get("restore_url")
            target = _decide_restore(current_url, last_agent, restore_url)
            if target and managed in live:
                try:
                    _cdp_call(live[managed]["webSocketDebuggerUrl"],
                              "Page.navigate", {"url": target}, timeout=15.0)
                    out["restored"] = target
                    _log(f"hygiene restore managed tab -> {target!r} "
                         f"(was {current_url!r})")
                except Exception as e:
                    out["skipped"] = f"navigate failed: {e}"
                    _log(f"hygiene restore FAILED: {e}")
            elif restore_url:
                reason = ("already at restore point" if current_url == restore_url
                          else "user changed tab since agent use "
                               f"(now {current_url!r}, last agent {last_agent!r})")
                out["skipped"] = reason
                _log(f"hygiene restore skipped: {reason}")
            else:
                out["skipped"] = "no restore point (managed tab did not exist pre-use)"
                _log("hygiene restore skipped: no restore point")
            # Close tabs THIS process created, except managed / keep-list.
            # The last-page-tab spare rule: keep at least one page alive.
            created = set(_PROC["created_here"]) | set(state.get("created") or [])
            created.discard(managed)
            n_pages = len([t for t in pages if t.get("type") == "page"])
            for tid in sorted(created):
                t = live.get(tid)
                if t is None:
                    continue
                if any(p in (t.get("url") or "") for p in pats):
                    continue
                if n_pages - len(out["closed"]) <= 1:
                    _log(f"hygiene close skipped (last page tab): {tid}")
                    break
                if _close_target(tid):
                    out["closed"].append(t.get("url", tid))
                    _log(f"hygiene closed own tab {t.get('url', tid)!r}")
            rec["consumed_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            _save_hygiene(rec)
    except Exception as e:
        _log(f"hygiene restore_on_exit failed: {e}")
        out["skipped"] = str(e)
    return out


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
    # Ronde 11 (S7): laporkan URL AKHIR, bukan URL yang diminta.
    # youtube.com/feed/trending dialihkan YouTube ke https://www.youtube.com/
    # (terbukti live 29 Nov 2026: open mengembalikan judul "Beranda -
    # YouTube", location akhir youtube.com/) — mengembalikan URL yang
    # diminta membuat model percaya ia sedang membaca halaman trending,
    # padahal yang dibaca adalah Beranda. Judul juga dibaca ulang di
    # akhir agar konsisten dengan URL akhir.
    try:
        final_url = _cdp_eval(ws_url, "window.location.href",
                              timeout=5.0) or url
    except Exception:
        final_url = url
    try:
        final_title = _cdp_eval(ws_url, "document.title",
                                timeout=5.0) or title
    except Exception:
        final_title = title
    return {"url": final_url, "requested_url": url, "title": final_title,
            "redirected": final_url.rstrip("/") != url.rstrip("/")}


def dedupe_titles(titles):
    """Judul video unik, urutan tampil dipertahankan. Pure."""
    seen = set()
    out = []
    for t in titles or []:
        t = (t or "").strip()
        if not t or t in seen:
            continue
        # Durasi ("1.00.30", "15.23") dan label UI bukan judul.
        if re.fullmatch(r"\d{1,2}[.:]\d{2}([.:]\d{2})?", t):
            continue
        seen.add(t)
        out.append(t)
    return out


def is_youtube_home_url(url):
    """True bila URL adalah halaman feed YouTube (Beranda / trending
    yang dialihkan) — bukan halaman video / search / channel. Pure."""
    try:
        p = urllib.parse.urlparse(url or "")
    except Exception:
        return False
    if not p.netloc.endswith("youtube.com"):
        return False
    return p.path.rstrip("/") in ("", "/feed/trending", "/feed/explore")


def youtube_titles_block(titles, url):
    """Blok terstruktur judul video untuk di-prepend ke browser_read.
    Pure. Kosong bila tidak ada judul."""
    items = dedupe_titles(titles)
    if not items:
        return ""
    lines = [
        "VIDEO TITLES ON THIS PAGE (in the order they appear):",
        ("NOTE: YouTube redirects /feed/trending to the home page "
         "(Beranda) in this session — there is no separate trending "
         "ranking on this page. The titles below are the videos shown "
         "on the home page, in display order, NOT an official trending "
         "ranking. Answer from these titles and say plainly that they "
         "come from the home page."),
    ]
    lines += [f"{i + 1}. {t}" for i, t in enumerate(items[:12])]
    return "\n".join(lines)


_YT_TITLES_JS = """(() => {
  const out = [];
  for (const a of document.querySelectorAll('a#video-title[title]')) {
    out.push(a.getAttribute('title').trim());
    if (out.length >= 12) return out;
  }
  if (out.length < 3) {
    for (const a of document.querySelectorAll('a[href*="/watch?"]')) {
      const t = (a.getAttribute('title') || a.textContent || '').trim();
      if (t.length > 15) out.push(t);
      if (out.length >= 12) break;
    }
  }
  return out;
})()"""


# ------------------------------------------------------------------- tools
def _ok(**fields) -> dict:
    out = {"ok": True}
    out.update(fields)
    return out


def _fail(error: str) -> dict:
    return {"ok": False, "error": str(error)[:500]}


def tool_browser_open(args: dict) -> dict:
    try:
        url = (args or {}).get("url", "")
        if not url.startswith(("http://", "https://")):
            return _fail("browser_open needs a full http(s) URL")
        _tidy_tabs()
        _snapshot_tabs()  # hygiene v1.1.0: record pre-use tabs + restore point
        tab = _managed_tab()
        if tab.get("id") and tab["id"] not in _PROC["created_here"]:
            _PROC["created_here"].append(tab["id"])
        info = _navigate_and_wait(tab, url)
        _PROC["navigated"] = True
        _note_current_url()
        note = ("Opened in the agent's managed tab (the persistent "
                "Chrome).")
        if info.get("redirected"):
            note += (f" NOTE: the requested URL redirected to "
                     f"{info['url']} — answer from the page actually "
                     f"loaded, not from the requested URL.")
        return _ok(url=info["url"], title=info.get("title", ""),
                   requested_url=info.get("requested_url", url),
                   redirected=bool(info.get("redirected")), note=note)
    except Exception as e:
        return _fail(f"browser_open: {e}")


def tool_browser_wait(args: dict) -> dict:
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
        started = time.time()
        while time.time() < deadline:
            try:
                count = int(_cdp_eval(ws_url, expr, timeout=5.0) or 0)
            except Exception:
                count = 0
            if count > 0:
                break
            time.sleep(1.0)
        return _ok(selector=selector, count=count,
                   waited_s=round(time.time() - started, 1), ready=count > 0)
    except Exception as e:
        return _fail(f"browser_wait: {e}")


def tool_browser_scroll(args: dict) -> dict:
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


def tool_browser_click_post(args: dict) -> dict:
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
        _PROC["navigated"] = True
        _note_current_url()
        time.sleep(2.0)
        text = _cdp_eval(ws_url, "document.body ? document.body.innerText.slice(0, 6000) : ''", timeout=10.0) or ""
        return _ok(url=url, title=info.get("title", ""), text=text)
    except Exception as e:
        return _fail(f"browser_click_post: {e}")


def tool_browser_read(args: dict) -> dict:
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
        # Ronde 11 (S7): di halaman feed YouTube, prepend daftar judul
        # video terstruktur dari DOM. innerText mentah mencampur
        # navigasi/iklan/durasi sehingga model berputar mencari
        # "trending" yang tidak ada (r10 Discord 0/2) — padahal judul
        # ADA di halaman (48 link /watch? terukur live 29 Nov).
        # Hanya untuk halaman feed (Beranda/trending); halaman video /
        # search / channel tidak disentuh.
        if is_youtube_home_url(url):
            try:
                titles = _cdp_eval(ws_url, _YT_TITLES_JS, timeout=10.0)
            except Exception:
                titles = []
            block = youtube_titles_block(titles, url)
            if block:
                text = block + "\n\n" + text
        return _ok(url=url, title=title, text=text[:max_chars])
    except Exception as e:
        return _fail(f"browser_read: {e}")


def tool_browser_click(args: dict) -> dict:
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


def tool_browser_type(args: dict) -> dict:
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
        # Find the field: explicit selector, else the first visible text
        # field (textarea / text+search input / contenteditable — Gemini's
        # prompt box is a contenteditable div, Google's is a textarea).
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
        # Real input pipeline (Input.insertText) so React-controlled fields
        # (Gemini, Google) pick the text up — setting .value via JS does not.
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


def tool_browser_back(args: dict) -> dict:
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


def tool_browser_list_tabs(args: dict) -> dict:
    """Read-only: list Chrome page tabs (id, url, title, managed flag).

    Hygiene v1.1.0. Closes nothing, navigates nothing — the model (or a
    diagnostic) can see which tabs exist before deciding anything.
    """
    try:
        state = _load_state()
        managed = state.get("managed")
        tabs = [{
            "id": t.get("id"),
            "url": t.get("url", ""),
            "title": t.get("title", ""),
            "managed": t.get("id") == managed,
        } for t in _list_pages()]
        return _ok(tabs=tabs, managed=managed, count=len(tabs))
    except Exception as e:
        return _fail(f"browser_list_tabs: {e}")


def tool_browser_done(args: dict) -> dict:
    """Explicit end-of-use: close own created tabs + restore managed tab.

    Hygiene v1.1.0. Call this when the browsing task is finished — but
    you do NOT have to remember: the server runs the same cleanup when
    its process exits, and the on_session_end hook runs it at turn end.
    Never closes the user's tabs or the managed tab itself; restore is
    skipped if the user navigated the tab after the agent (see _decide_restore).
    """
    try:
        _tidy_tabs()
        out = _restore_on_exit()
        _PROC["navigated"] = False  # done once; exit-time restore must not repeat
        return _ok(restored=out.get("restored"), closed=out.get("closed", []),
                   skipped=out.get("skipped"))
    except Exception as e:
        return _fail(f"browser_done: {e}")


TOOLS = [
    ("browser_open", tool_browser_open, {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Full https URL to open, e.g. https://x.com/home"},
        },
        "required": ["url"],
    }, "USE THIS FIRST for any web browsing — open a web page in the agent's ONE managed browser tab (the persistent Chrome, already logged in). Use this to open X, Threads, Facebook, or any page — do NOT use browser_exec or browser_cdp, and do not open new tabs yourself. Arguments: url (full https URL, required). Returns the page title and URL after load."),
    ("browser_wait", tool_browser_wait, {
        "type": "object",
        "properties": {
            "selector": {"type": "string", "description": "CSS selector to wait for, e.g. 'article'"},
            "timeout_s": {"type": "number", "description": "Max seconds to wait (default 30)"},
        },
        "required": [],
    }, "Wait until page content appears in the managed tab. Feeds like X load their posts seconds AFTER the page loads, so ALWAYS call this after browser_open before reading or clicking — otherwise you will see an empty page and wrongly conclude there is a login wall. Arguments: selector (CSS selector, default 'article'), timeout_s (default 30). On Threads the feed items are NOT <article> elements — wait on 'a[href*=\"/post/\"]' there instead. On YouTube wait on 'a[href*=\"/watch?\"]'; on Facebook on 'div[role=\"article\"]'. Returns how many matches were found."),
    ("browser_scroll", tool_browser_scroll, {
        "type": "object",
        "properties": {
            "times": {"type": "integer", "description": "Number of viewport scrolls"},
            "pause_s": {"type": "number", "description": "Seconds to pause between scrolls"},
        },
        "required": [],
    }, "Scroll the managed browser tab down to load more feed posts. Arguments: times (how many viewport scrolls, default 1), pause_s (pause between scrolls, default 1.5). Returns the number of posts (articles) now on the page."),
    ("browser_click_post", tool_browser_click_post, {
        "type": "object",
        "properties": {
            "index": {"type": "integer", "description": "Which post to open, 0 = first"},
        },
        "required": [],
    }, "Open one post from the feed in detail (with its replies). Works on X (/status/), Threads (/post/), YouTube (/watch?, /shorts/), Facebook (/posts/), Reddit (/comments/). Use after browser_open + browser_wait. Arguments: index (0 = first post on the page, 1 = second, default 0). Returns the post URL, title, and full text including replies. Do NOT click with browser_exec JS or computer_use — use this tool."),
    ("browser_read", tool_browser_read, {
        "type": "object",
        "properties": {
            "max_chars": {"type": "integer", "description": "Max characters of body text to return"},
        },
        "required": [],
    }, "Read the current page in the managed browser tab: URL, title, and body text. Use after browser_open/browser_wait/browser_scroll to see what is on the page. Arguments: max_chars (default 4000)."),
    ("browser_click", tool_browser_click, {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "Visible text of the button or link to click"},
        },
        "required": ["text"],
    }, "Click a button or link on the current page by its visible text — e.g. 'Show more', 'Show more replies', 'Following'. Icon buttons with no visible text are matched by their aria-label or title instead (e.g. Gemini's send button, aria-label 'Kirim pesan'). Use this for buttons and menus; do NOT use browser_exec JS or computer_use to click. Arguments: text (the visible words — or the button's aria-label — on what to click, required). Returns what was clicked and the new URL."),
    ("browser_type", tool_browser_type, {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "Text to type, e.g. a Gemini prompt or a Google search query"},
            "selector": {"type": "string", "description": "Optional CSS selector for the field, e.g. 'textarea[name=\"q\"]'"},
            "submit": {"type": "boolean", "description": "Press Enter after typing (default false)"},
        },
        "required": ["text"],
    }, "Type text into a text field on the current page — a search box, a chat prompt (Gemini), a comment box. Use after browser_open. If selector is omitted, types into the first visible text field. Set submit=true to press Enter afterwards (sends a Gemini prompt / submits a Google search). After submit=true on a chat prompt, the answer takes several seconds — call browser_read again after a short wait; do NOT conclude it failed from the first read. Do NOT use browser_exec or computer_use to type. Arguments: text (required), selector (optional), submit (optional, default false). Returns what was typed and the page URL/title."),
    ("browser_back", tool_browser_back, {
        "type": "object",
        "properties": {},
        "required": [],
    }, "Go back one page in the managed browser tab — use after browser_click_post to return to the feed. Takes no arguments."),
    ("browser_list_tabs", tool_browser_list_tabs, {
        "type": "object",
        "properties": {},
        "required": [],
    }, "List the Chrome page tabs (URL + title each, flagged which one is the agent's managed tab). Read-only: closes nothing, navigates nothing. Use it to see what is open before/after browsing."),
    ("browser_done", tool_browser_done, {
        "type": "object",
        "properties": {},
        "required": [],
    }, "Finish browsing: close tabs the agent created and return the managed tab to the page it showed before this browsing session (skipped automatically if the user has used the tab since). Call this when the browsing task is done — cleanup also runs automatically when the browser session ends, so this is a courtesy, not a requirement."),
]

_HANDLERS = {name: fn for name, fn, _, _ in TOOLS}


# ------------------------------------------------------------- MCP (stdio)
def _send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _result(msg_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id,
            "error": {"code": code, "message": message}}


def _handle(msg: dict):
    method = msg.get("method")
    msg_id = msg.get("id")
    if method == "initialize":
        params = msg.get("params") or {}
        want = params.get("protocolVersion") or "2024-11-05"
        version = want if want in KNOWN_PROTOCOLS else "2024-11-05"
        _log(f"initialize (client protocol {want}, answering {version})")
        return _result(msg_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "ambient_browser", "version": VERSION},
        })
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        tools = [{
            "name": name,
            "description": VIA_TOOL_CALL + desc,
            "inputSchema": schema,
        } for name, _, schema, desc in TOOLS]
        return _result(msg_id, {"tools": tools})
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name", "")
        args = params.get("arguments") or {}
        fn = _HANDLERS.get(name)
        if fn is None:
            return _result(msg_id, {
                "content": [{"type": "text", "text": json.dumps(
                    _fail(f"unknown tool: {name}"), ensure_ascii=False)}],
                "isError": True,
            })
        _log(f"tools/call {name} {json.dumps(args)[:200]}")
        try:
            out = fn(args)
            if out.get("ok", True):
                _note_current_url()  # hygiene v1.1.0: track last NAO URL
            return _result(msg_id, {
                "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                "isError": not out.get("ok", True),
            })
        except Exception as e:
            _log(f"tools/call {name} raised: {e}")
            return _result(msg_id, {
                "content": [{"type": "text", "text": json.dumps(
                    _fail(f"{name}: {e}"), ensure_ascii=False)}],
                "isError": True,
            })
    if msg_id is None:
        return None  # notification: no reply
    return _error(msg_id, -32601, f"Method not found: {method}")


def main() -> None:
    _log(f"ambient-browser MCP server v{VERSION} starting (stdio)")
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception as e:
                _log(f"bad JSON on stdin: {e}")
                continue
            try:
                resp = _handle(msg)
            except Exception as e:
                _log(f"handler error: {e}")
                resp = _error(msg.get("id"), -32603, f"Internal error: {e}")
            if resp is not None:
                _send(resp)
    finally:
        # Hygiene v1.1.0: stdin closed = end of this server's use.
        # Restore the managed tab / close own tabs (guarded: skipped if
        # the user touched the tab since, or if this process never navigated).
        try:
            _restore_on_exit()
        except Exception as e:
            _log(f"exit restore failed: {e}")
        _log("stdin closed, exiting")


if __name__ == "__main__":
    main()
