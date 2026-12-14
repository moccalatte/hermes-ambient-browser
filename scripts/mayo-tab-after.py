#!/usr/bin/env python3
"""Hermes hook: browser-tab "AFTER" enforcer for the Mayo profile
(D44-tab-close).

Closes the agent's tabs even when the agent never calls browser_done,
even when the turn ends by timeout / graceful kill — as far as the
hook layer can observe. Depends on neither the agent nor the MCP
server process (whose live instance is ONE for all sessions, D43).

Events (registered in the Mayo config.yaml + Mayo allowlist, phase 2):
- post_tool_call, matcher mcp__ambient_browser__browser_done
  (verify browser_done's closed[] claim against live CDP, then close
  any leftover agent tabs that slipped through).
- on_session_end (no matcher — matchers only apply to tool events):
  close leftover agent tabs at the end of every turn.

How it works (diff-close against the BEFORE hook's snapshot):
- The BEFORE hook (clear-tabs-before-browser.py, pre_tool_call) writes
  a per-turn tab snapshot to
  ~/.local/share/browser-tools/hook-snapshots/
  <session_id>__<turn_id>.json BEFORE cleaning up. This hook reads
  that snapshot as the baseline: a live tab NOT in the baseline is a
  tab that appeared during the agent's turn -> a close candidate.
- R5-A1 (P0, 2026-12-04): candidates are NO LONGER closed blindly.
  Round 4 proved raw diff-close kills tabs across sessions: one
  session closed another session's 'https://x.com/home' tab —
  assumption R3-5 §7.3 ("the stale-claim vector dries up on its own")
  proved WRONG for this hook. Now every candidate must be ATTRIBUTED
  to a DEAD agent owner before it closes, via the same two signals
  as the MCP v1.4.0 discriminator (R3-5):
  (a) openerId via CDP Target.getTargets (stdlib websocket, the same
      pattern as ambient-browser-mcp.py _target_openers and
      browser-tab-cleanup-hook.py _WS);
  (b) the MCP registry in STATE ambient-browser-tab.json
      (tabs{pid: own tab}, seen{tid: pid}, created[]) + hygiene
      created_by_agent.
  Rule (decide_closes, pure + tested): close ONLY an own tab whose
  owner pid is dead, a click-child of an own tab whose owner is
  dead, or a created[] tab with no pid record whose opener is None.
  Everything else is SPARED: own tabs / click-children / seen{}
  claims of a process that is STILL ALIVE, tabs whose opener is not
  an agent own tab, and tabs with no attribution at all (opener None
  + no STATE record). Failure direction: leak, never kill — same as
  R3-5.
- NEVER closes: baseline tabs, tabs matching the keep-list
  ~/.config/browser-tools/keep-tabs.txt, the LAST page tab (closing
  it makes Chrome quit — rule of 2026-11-14).
- If there is no snapshot for this (session, turn) -> NO-OP + log.
  Reason: without a baseline the hook cannot tell agent tabs from
  the user's tabs. (No fallback to the MCP hygiene file: that file
  is stale per notes-d43.md §12 and is rewritten by every MCP
  process.)
- If the opener signal is unreadable (Target.getTargets fails) ->
  degraded mode: only STATE-recorded own tabs with a dead owner may
  close; the rest are spared + logged. If STATE/hygiene is
  unreadable -> nothing closes (unknown attribution = do not kill).
- Verification: after closing, re-read /json/list; anything still
  alive is reported as still_open (not a success claim).

Honest limits (not implementation failures — hook-layer limits):
- SIGKILL on the worker (kill -9 / a timeout that kills the process)
  cannot be observed by any in-process hook: on_session_end only
  fires on a graceful turn end + the shutdown path. Leftovers from
  that case are caught by the NEXT browser turn's BEFORE hook (close
  non-keep) + the MCP v1.3.5 exit diff-close / orphan sweep.
- A tab opened FROM an agent tab by anything other than an agent
  click (e.g. the user clicking a link INSIDE the agent tab — which
  they never do; that tab is exclusive to the session) cannot be
  told apart from an agent click — the same limit as the MCP v1.4.0
  discriminator (R3-5 §2 header).
- Two sessions sharing ONE MCP server process share one own tab: the
  hook cannot tell session A's click-children from session B's
  inside that server (both have opener == the same own tab). What
  the hook guarantees: it never closes a tab owned by a process that
  is STILL ALIVE, and never closes an unattributed tab. Orphans left
  by a dead server close as orphans (this hook's backstop job).
- openerId only means something while the opener tab is STILL ALIVE
  (proven live R5-A1 2026-12-04 07:44Z: a click-child whose opener
  tab had already been closed by cron reported openerId None — that
  child became unattributed and was spared). So the opener-orphan
  rule only runs while the dead owner's own tab is still open when
  the hook reads Target.getTargets; if it closed first (via cron /
  MCP), the child leaks — it is not killed. This is a Chrome-signal
  limit, not a hook limit: the MCP _opener_veto has the same
  property.
- v1.2 (Fix Phase W-D item 23, 2026-12-07): the limit above is
  CLOSED for the same-session window — MCP v1.4.4 now records proven
  opener->child links (opener == own tab when _tidy_tabs claims) in
  STATE "opener_links", and this hook reads those links as substitute
  evidence for the live signal: the new "opener-orphan-link" rule
  closes a click-child when its link names an own tab owned by a
  DEAD pid, the tab URL is still the same as when the link was
  recorded (a re-navigated tab may be the user's now), and the link
  is <24 hours old. No link, changed URL, or expired link -> still
  spared (leak). Links do NOT cross the baseline: a child already in
  the next session's snapshot stays that session's (the user's rule)
  — the link window is the same session, after its opener died
  first.

Fail-open: every error is swallowed, always exit 0, stdout always
JSON "{}".
Test mode: session_id starting with "test-" (used by
`hermes hooks test`) -> dry-run only: count + log, close nothing,
write no claim flag.

Audit log: ~/.local/share/browser-tools/hook-tab-after.log
Claim flag (read by mayo-tab-claim-guard.py, pre_llm_call):
  ~/.local/share/browser-tools/claim-flags/<session_id>.json
Close/summary lines end with "hook=v1.1" so the log alone shows the
new code is active (the clear-tabs-before-browser v2.5 pattern).

M2 (Follow-up Fixes B2f — CANDIDATE, not deployed): after diff-close,
the on_session_end event also runs the claim-guard catch-up
(_run_claim_catchup -> mayo-tab-claim-guard.catchup_check): it
re-judges general claims over the last assistant message from
state.db (mode=ro), for turns whose post_llm_call went missing
(anomaly B2e: on_session_end was proven to fire when post_llm_call
was missing). The guard is NOT registered for on_session_end itself
— it deliberately rides this already-registered, proven-to-fire
event so M2 gains no new silent-failure surface. If the guard file
is missing / fails to load, the catch-up is skipped (fail-open) and
diff-close still runs.
"""
import base64
import hashlib
import json
import os
import re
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
SNAP_DIR = BASE / "hook-snapshots"
LOG = BASE / "hook-tab-after.log"
FLAG_DIR = BASE / "claim-flags"
STATE_FILE = BASE / "ambient-browser-tab.json"
HYGIENE_FILE = BASE / "ambient-browser-hygiene.json"
KEEP_FILE = Path.home() / ".config" / "browser-tools" / "keep-tabs.txt"
CDP = os.environ.get("BROWSER_CDP_URL", "http://127.0.0.1:9222")
HOOK_VERSION = "1.2"

BROWSER_DONE_NAMES = {
    "mcp__ambient_browser__browser_done",
    "browser_done",
}


def log(msg: str) -> None:
    try:
        BASE.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " " + msg + "\n")
    except OSError:
        pass


def safe_id(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]", "_", s or "")
    return s[:120] or "nosession"


def turn_key(session: str, turn: str) -> str:
    """Snapshot key per (session, turn) — the SAME as
    clear-tabs-before-browser.py (D44-F3). A Hermes turn_id
    "{session}:{task}:{rand8}" (~150 chars) is truncated by safe_id()
    to 120 chars, so every turn of one session would collide; a
    12-hex SHA-1 hash of the whole turn keeps turns apart, and the
    same turn -> the same key. MUST stay identical to the BEFORE
    hook's formula, or the baseline snapshot is never found."""
    t = turn or "noturn"
    digest = hashlib.sha1(t.encode("utf-8")).hexdigest()[:12]
    return f"{safe_id(session)}__{safe_id(t)[:60]}-{digest}"


def _keep_patterns() -> list:
    pats = []
    try:
        if KEEP_FILE.exists():
            for line in KEEP_FILE.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    pats.append(line)
    except Exception:
        pass
    return pats


def _is_keep(url: str, pats: list) -> bool:
    return any(p in url for p in pats)


def _list_pages() -> list:
    """Live page targets from CDP; [] if CDP is unreachable (fail-open)."""
    try:
        with urllib.request.urlopen(CDP + "/json/list", timeout=5) as r:
            targets = json.load(r)
        return [t for t in targets if t.get("type") == "page"]
    except Exception as exc:
        log(f"list_pages failed: {exc}")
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


# --- minimal WebSocket client (stdlib, mirroring ambient-browser-mcp.py
# --- _WS and browser-tab-cleanup-hook.py _WS: this hook runs in the
# --- system interpreter with no dependencies, so the client is copied
# --- into the file (not imported) to add no new failure surface. ---
class _WS:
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
        req = (f"GET {self.path} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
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
                raise ConnectionError("websocket closed mid-frame")
            data += chunk
        return data

    def send_text(self, payload: str) -> None:
        raw = payload.encode()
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
            mask = self._read_exact(4) if b2 & 0x80 else None
            payload = self._read_exact(ln) if ln else b""
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if op == 0x9:  # ping -> pong
                m = secrets.token_bytes(4)
                h = bytearray([0x8A, 0x80 | len(payload)]) + m
                self.sock.sendall(bytes(h) + bytes(b ^ m[i % 4] for i, b in enumerate(payload)))
                continue
            if op == 0x8:
                raise ConnectionError("websocket closed by server")
            if op in (0x1, 0x0):
                parts.append(payload)
                if fin:
                    return b"".join(parts).decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass


def _cdp_call(ws_url: str, method: str, params: dict | None = None,
              timeout: float = 15.0) -> dict:
    """One CDP call on a fresh WS connection; returns result dict or raises."""
    ws = _WS(ws_url, timeout=timeout)
    try:
        ws.send_text(json.dumps({"id": 1, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            msg = json.loads(ws.recv_text())
            if msg.get("id") == 1:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result", {})
        raise TimeoutError(f"CDP {method}: no reply in {timeout}s")
    finally:
        ws.close()


def _browser_ws_url() -> str | None:
    try:
        with urllib.request.urlopen(CDP + "/json/version", timeout=5) as r:
            return json.load(r).get("webSocketDebuggerUrl")
    except Exception:
        return None


def _target_openers() -> dict | None:
    """Best-effort {targetId: openerId or None} via Target.getTargets.

    R5-A1: mirror of MCP v1.4.0 _target_openers (R3-5). A tab Chrome
    opened FROM another tab reports openerId == its opener tab's id;
    a tab opened via Ctrl+T / typed URL / /json/new reports openerId
    None. Returns None when the CDP fetch fails — the caller MUST
    enter degraded mode (do not close on baseline-diff alone; that is
    exactly the R4-3b kill). A failed fetch never crashes.
    """
    try:
        ws = _browser_ws_url()
        if not ws:
            return None
        res = _cdp_call(ws, "Target.getTargets", timeout=10.0)
        out = {}
        for t in res.get("targetInfos", []):
            tid = t.get("targetId")
            if tid:
                out[tid] = t.get("openerId")
        return out
    except Exception as exc:
        log(f"target openers unavailable: {exc}")
        return None


def _pid_alive(pid) -> bool:
    """True if a pid is a live process (mirror of ambient-browser-mcp.py)."""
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


def _load_registry() -> tuple:
    """MCP attribution registry (STATE + hygiene), best-effort.

    Returns (registry, ok). registry = {"tabs_by_pid": {pid_str: tid},
    "seen": {tid: pid}, "created": set(tid), "hygiene_created":
    set(tid), "opener_links": {tid: {"opener", "url", "ts"}} (v1.2).
    "tabs" = each MCP server process's own tab; "seen" = tabs claimed
    by each process; "created" = every own tab the server ever made
    (written by the MCP only when creating an own tab — user tabs
    never land here); "hygiene_created" = created_by_agent from
    hygiene. ok=False when either file is unreadable (a torn read
    from a concurrent write / missing) — the caller then treats
    attribution as unknown (fail-safe: spare). Never raises, takes no
    lock (read only; a torn read -> JSON error -> ok=False).
    """
    reg = {"tabs_by_pid": {}, "seen": {}, "created": set(),
           "hygiene_created": set(), "opener_links": {}}
    ok = True
    try:
        if STATE_FILE.exists():
            st = json.loads(STATE_FILE.read_text())
            reg["tabs_by_pid"] = {str(p): t for p, t in
                                  (st.get("tabs") or {}).items() if t}
            reg["seen"] = {t: p for t, p in
                           (st.get("seen") or {}).items() if t}
            reg["created"] = {t for t in (st.get("created") or []) if t}
            reg["opener_links"] = {t: v for t, v in
                                   (st.get("opener_links") or {}).items() if t}
        else:
            ok = False
    except Exception:
        ok = False
    try:
        if HYGIENE_FILE.exists():
            rec = json.loads(HYGIENE_FILE.read_text())
            reg["hygiene_created"] = {t for t in
                                      (rec.get("created_by_agent") or []) if t}
    except Exception:
        ok = False
    return reg, ok


def find_baseline(session: str, turn: str):
    """The BEFORE hook's snapshot for this (session, turn).

    Returns (baseline_ids:set, source:str) or (None, reason:str).
    """
    key = turn_key(session, turn)
    exact = SNAP_DIR / f"{key}.json"
    try:
        if exact.exists():
            tabs = json.loads(exact.read_text())
            return {t.get("id") for t in tabs if t.get("id")}, f"snapshot {key}"
    except Exception:
        pass
    try:
        cands = sorted(SNAP_DIR.glob(f"{safe_id(session)}__*.json"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        if cands:
            tabs = json.loads(cands[0].read_text())
            return {t.get("id") for t in tabs if t.get("id")}, f"snapshot {cands[0].name}"
    except Exception:
        pass
    return None, "no baseline snapshot for this session/turn"


def _link_fresh(link: dict) -> bool:
    """True when an opener-link is <24 hours old (v1.2)."""
    try:
        ts = datetime.fromisoformat(str((link or {}).get("ts") or "").replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - ts).total_seconds()
        return 0 <= age <= 24 * 3600
    except Exception:
        return False


def decide_closes(live_pages: list, baseline_ids: set, keep_pats: list,
                  openers: dict | None = None, registry: dict | None = None):
    """Pure: which tabs may close — session-aware (R5-A1).

    Returns (to_close, spared_url_or_None, kept_urls, reasons) with
    reasons = {tab id: "close:<rule>" / "spare:<rule>"} for every
    non-baseline non-keep candidate (audit trail; baseline/keep tabs
    are not candidates and carry no reason).

    A candidate closes ONLY when attributed to a DEAD agent owner
    (leak, never kill — the R3-5 direction, applied to the hook):
      close own-tab-orphan: the tab is a STATE-recorded own tab
          whose owner pid is dead;
      close opener-orphan: the tab's opener is a STATE-recorded own
          tab whose owner pid is dead (click-child of a dead
          session);
      close seen-orphan: (removed — subsumed by opener-orphan: if
          the opener is a dead owner's own tab, opener-orphan already
          closes it; if that owner's own tab already closed + was
          pruned from tabs{}, no source can prove that opener — the
          child is spared, the same direction as the MCP opener veto
          _opener_veto for an owner whose record is gone);
      close created-orphan: the tab is in STATE created[] / hygiene
          created_by_agent, with no pid record at all, opener None
          (an own tab whose pid record was pruned — agent-made by
          construction, not a user tab);
      close opener-orphan-link (v1.2): the persistent STATE
          "opener_links" link names this tab a click-child of an own
          tab owned by a DEAD pid, the tab URL is still the same as
          when the link was recorded, the link is <24 hours old —
          substitute evidence for the live opener signal, already
          gone because its opener closed first;
      close own-tab-orphan-degraded: the opener signal is unreadable
          — only the STATE-only rules above still run, the rest are
          spared.
    Everything else is SPARED (never closed):
      baseline / keep-list / last-page (old rules, kept);
      spare own-tab-live: the tab is the own tab of an MCP process
          that is STILL ALIVE (another session's work tab — the
          R4-3b victim);
      spare opener-live: the tab's opener is the own tab of a process
          that is STILL ALIVE (click-child of another live session);
      spare seen-live: the tab is claimed in STATE seen{} by a pid
          that is STILL ALIVE (that server has the right to clean
          it up);
      spare opener-not-agent: the opener is a tab that is no agent's
          own tab (opened from a user tab / non-agent tab);
      spare unattributed: opener None and no STATE record at all
          (the user's Ctrl+T / typed URL, /json/new from another
          tool);
      spare seen-opener-mismatch: the seen{} owner is dead but the
          opener is NOT that owner's own tab (stale v1.3.9 claim —
          leak);
      spare opener-unknown: the opener signal is unreadable and the
          tab is not a dead owner's own tab (degraded mode).

    openers=None means Target.getTargets failed (degraded).
    registry=None means STATE/hygiene is unreadable (degraded):
    without a registry no close rule can run, so nothing closes.
    Defaults (None/None) = the safest mode: close nothing — the
    caller MUST fill both from live signals.
    """
    reg = registry or {"tabs_by_pid": {}, "seen": {}, "created": set(),
                       "hygiene_created": set()}
    tabs_by_pid = reg.get("tabs_by_pid") or {}
    seen = reg.get("seen") or {}
    created = set(reg.get("created") or []) | set(reg.get("hygiene_created") or [])
    own_live = {tid for pid, tid in tabs_by_pid.items() if _pid_alive(pid)}
    own_dead = {tid for pid, tid in tabs_by_pid.items() if not _pid_alive(pid)}
    links = reg.get("opener_links") or {}
    openers_known = openers is not None
    openers = openers or {}

    kept = []
    candidates = []  # list[(tab, reason)]
    reasons = {}
    for t in live_pages:
        tid = t.get("id")
        url = t.get("url", "")
        if tid in baseline_ids or _is_keep(url, keep_pats):
            kept.append(url)
            continue
        opener = openers.get(tid) if openers_known else None
        # --- spare: live owner (another session's tab / this
        # --- session's still running — that server cleans it up). ---
        if tid in own_live:
            reasons[tid] = "spare:own-tab-live"
            kept.append(url)
            continue
        if opener is not None and opener in own_live:
            reasons[tid] = "spare:opener-live"
            kept.append(url)
            continue
        owner = seen.get(tid)
        if owner is not None and _pid_alive(owner):
            reasons[tid] = "spare:seen-live"
            kept.append(url)
            continue
        # --- v1.2: persistent opener link — the opener died first,
        # --- but the MCP recorded the proof while it was alive. This
        # --- rule runs in normal AND degraded mode (its evidence is
        # --- from STATE, not the live signal). ---
        link = links.get(tid) or {}
        if (isinstance(link, dict) and link.get("opener") in own_dead
                and link.get("url") == url and _link_fresh(link)):
            candidates.append((t, "close:opener-orphan-link"))
            reasons[tid] = "close:opener-orphan-link"
            continue
        # --- degraded: opener signal dead — STATE-only rules only. ---
        if not openers_known:
            if tid in own_dead:
                candidates.append((t, "close:own-tab-orphan-degraded"))
                reasons[tid] = "close:own-tab-orphan-degraded"
            else:
                reasons[tid] = "spare:opener-unknown"
                kept.append(url)
            continue
        # --- close: dead-owner orphan, opener-verified. ---
        if tid in own_dead:
            candidates.append((t, "close:own-tab-orphan"))
            reasons[tid] = "close:own-tab-orphan"
            continue
        if opener is not None and opener in own_dead:
            candidates.append((t, "close:opener-orphan"))
            reasons[tid] = "close:opener-orphan"
            continue
        if (tid in created and tid not in tabs_by_pid.values()
                and tid not in seen and opener is None):
            candidates.append((t, "close:created-orphan"))
            reasons[tid] = "close:created-orphan"
            continue
        # --- spare: attributed to no agent owner at all. ---
        if opener is not None:
            reasons[tid] = "spare:opener-not-agent"
        elif owner is not None:
            reasons[tid] = "spare:seen-opener-mismatch"
        else:
            reasons[tid] = "spare:unattributed"
        kept.append(url)
    # Last-page guard (old rule, kept): never close the last
    # page — Chrome quits if that happens.
    to_close = [t for t, _ in candidates]
    spared = None
    if to_close and len(to_close) >= len(live_pages):
        spare = next((t for t, _ in candidates
                      if t.get("url", "").startswith("chrome://newtab")), None)
        spare = spare or candidates[0][0]
        to_close.remove(spare)
        reasons[spare.get("id")] = "spare:last-page"
        spared = spare.get("url", "")
        kept.append(spared)
    return to_close, spared, kept, reasons


def _unwrap_result_text(result):
    """Extract the innermost dict from a browser_done tool result.

    D44-K5-live (proven from the read-only state.db of one session):
    the MCP result does NOT arrive as bare JSON — it is wrapped in an
    <untrusted_tool_result source="..."> envelope + preamble, and
    inside it {"result": "<JSON string of the _ok dict>"} (two JSON
    layers). One json.loads fails, so parse_claimed_closed was always
    None and live closed[] verification was ALWAYS skipped (4/4
    post_tool_call in that session). This function strips the
    envelope, then parses up to two layers; the old shapes (bare
    JSON / dict) are still accepted. Returns a dict or None.
    """
    if isinstance(result, dict):
        return result
    if not isinstance(result, str):
        return None
    text = result.strip()
    m = re.search(r"<untrusted_tool_result[^>]*>(.*)</untrusted_tool_result>",
                  text, re.DOTALL)
    if m:
        text = m.group(1).strip()
    # The trust preamble ("The following content was retrieved...")
    # inside the envelope precedes the JSON — parse from the first '{'.
    start = text.find("{")
    if start > 0:
        text = text[start:]
    try:
        data, _ = json.JSONDecoder().raw_decode(text)
    except Exception:
        return None
    if isinstance(data, dict) and isinstance(data.get("result"), str):
        try:
            inner = json.loads(data["result"])
            return inner if isinstance(inner, dict) else data
        except Exception:
            return data
    return data if isinstance(data, dict) else None


def parse_claimed_closed(result) -> list | None:
    """Extract the closed[] claim from a browser_done result (JSON
    string / dict / string wrapped in an <untrusted_tool_result>
    envelope).

    Returns the claim list (ids/URLs/titles) or None if unparseable.
    """
    data = _unwrap_result_text(result)
    if not isinstance(data, dict):
        return None
    closed = data.get("closed")
    if isinstance(closed, list):
        return [str(c) for c in closed]
    return None


def verify_claimed(claimed: list, live_pages: list) -> list:
    """Which closed[] claims are STILL alive in CDP (trace vs answer).

    Matches each claim entry against live tab id / URL / title.
    Returns the list of claims still open (empty = verified).
    """
    still = []
    for claim in claimed:
        for t in live_pages:
            if (claim == t.get("id")
                    or claim in (t.get("url") or "")
                    or claim in (t.get("title") or "")):
                still.append(claim)
                break
    return still


def write_claim_flag(session: str, source: str, still_open: list, detail: str) -> None:
    try:
        FLAG_DIR.mkdir(parents=True, exist_ok=True)
        rec = {
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "session_id": session,
            "source": source,
            "still_open": still_open,
            "detail": detail,
        }
        (FLAG_DIR / f"{safe_id(session)}.json").write_text(json.dumps(rec))
    except OSError:
        pass


def close_leftovers(session: str, turn: str, dry: bool) -> dict:
    """One diff-close pass. Returns a summary; never raises."""
    out = {"closed": [], "still_open": [], "skipped": None, "kept": 0,
           "reasons": {}, "spared": []}
    baseline, source = find_baseline(session, turn)
    if baseline is None:
        out["skipped"] = source
        log(f"after session={session} turn={turn}: NO-OP ({source})")
        return out
    live = _list_pages()
    if not live:
        out["skipped"] = "CDP unreachable or no pages (fail-open)"
        log(f"after session={session} turn={turn}: NO-OP (CDP unreachable)")
        return out
    pats = _keep_patterns()
    # R5-A1: attribution signals — opener map (CDP) + MCP registry (STATE).
    openers = _target_openers()
    registry, reg_ok = _load_registry()
    if openers is None:
        log(f"after session={session} turn={turn}: opener signal unavailable "
            f"(degraded mode — only dead-owner own tabs may close) "
            f"hook=v{HOOK_VERSION}")
    if not reg_ok:
        log(f"after session={session} turn={turn}: STATE/hygiene unreadable "
            f"(degraded mode — attribution unknown) hook=v{HOOK_VERSION}")
    to_close, spared, kept, reasons = decide_closes(
        live, baseline, pats, openers, registry)
    out["kept"] = len(kept)
    out["reasons"] = dict(reasons)
    url_by_id = {t.get("id"): t.get("url", "") for t in live}
    out["spared"] = [(url_by_id.get(tid, tid), why)
                     for tid, why in reasons.items()
                     if why.startswith("spare:")]
    if dry:
        for t in to_close:
            out["closed"].append(t.get("url", ""))
        log(f"after session={session} turn={turn}: DRY-RUN would close "
            f"{len(to_close)} (baseline {source}, kept={len(kept)}, "
            f"spared={spared!r}) hook=v{HOOK_VERSION}")
        for t in to_close:
            log(f"after session={session} turn={turn}: DRY-RUN would close "
                f"{t.get('url', '')!r} "
                f"({reasons.get(t.get('id'), '?')[6:]}) hook=v{HOOK_VERSION}")
        for url, why in out["spared"]:
            log(f"after session={session} turn={turn}: DRY-RUN spared "
                f"{url!r} ({why[6:]}) hook=v{HOOK_VERSION}")
        return out
    for t in to_close:
        url = t.get("url", "")
        why = reasons.get(t.get("id"), "?")[6:]
        if _close_target(t.get("id", "")):
            out["closed"].append(url)
            log(f"after session={session} turn={turn}: closed {url!r} "
                f"({why}) hook=v{HOOK_VERSION}")
        else:
            log(f"after session={session} turn={turn}: FAILED to close "
                f"{url!r} ({why}) hook=v{HOOK_VERSION}")
    # Post-close verification (not a claim of intent).
    live_after = _list_pages()
    live_ids = {t.get("id") for t in live_after}
    out["still_open"] = [t.get("url", "") for t in to_close
                         if t.get("id") in live_ids]
    if spared:
        log(f"after session={session} turn={turn}: spared last-page {spared!r} "
            f"hook=v{HOOK_VERSION}")
    for url, why in out["spared"]:
        if url != spared:
            log(f"after session={session} turn={turn}: spared {url!r} "
                f"({why[6:]}) hook=v{HOOK_VERSION}")
    log(f"after session={session} turn={turn}: closed={len(out['closed'])} "
        f"still_open={len(out['still_open'])} kept={len(kept)} baseline={source} "
        f"hook=v{HOOK_VERSION}")
    return out


def _run_claim_catchup(session: str, turn: str, dry: bool) -> None:
    """M2 (B2f): claim-guard catch-up on on_session_end.

    Loads mayo-tab-claim-guard.py (the same file as the live deploy,
    in the same directory) and calls catchup_check(). Always
    fail-open: any error is recorded in this hook's log, diff-close
    is undisturbed, exit stays 0. Env MAYO_CLAIM_GUARD_FILE is for
    tests only.
    """
    try:
        import importlib.util
        guard_path = os.environ.get(
            "MAYO_CLAIM_GUARD_FILE",
            str(Path(__file__).resolve().parent / "mayo-tab-claim-guard.py"))
        spec = importlib.util.spec_from_file_location(
            "mayo_tab_claim_guard", guard_path)
        if spec is None or spec.loader is None:
            log(f"catchup session={session}: guard module cannot be "
                f"loaded ({guard_path}) — skipped")
            return
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.catchup_check(session, turn, dry=dry)
    except Exception as exc:
        log(f"catchup session={session}: error (fail-open): {exc}")


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except Exception:
        payload = {}
    try:
        event = str(payload.get("hook_event_name") or "")
        tool = str(payload.get("tool_name") or "")
        session = str(payload.get("session_id") or "")
        extra = payload.get("extra") or {}
        turn = str(extra.get("turn_id") or extra.get("task_id") or "")
        profile = str(payload.get("profile") or "")
        dry = session.startswith("test-")
        # Double guard: post_tool_call only for browser_done.
        if event == "post_tool_call" and tool not in BROWSER_DONE_NAMES:
            print("{}")
            return 0
        out = close_leftovers(session, turn, dry)
        # M2 (B2f): claim-guard catch-up — on_session_end only, after
        # diff-close. post_tool_call runs no catch-up (the
        # browser_done claim is verified below via CDP).
        if event == "on_session_end":
            _run_claim_catchup(session, turn, dry)
        # Verify browser_done's closed[] claim against live CDP.
        if event == "post_tool_call" and tool in BROWSER_DONE_NAMES:
            claimed = parse_claimed_closed(extra.get("result"))
            if claimed is None:
                log(f"verify session={session}: browser_done result cannot "
                    f"be parsed (not closed[] JSON) — verification skipped")
            else:
                live = _list_pages()
                still = verify_claimed(claimed, live)
                if still:
                    log(f"verify session={session}: MISMATCH closed[] claim "
                        f"vs CDP — still open: {still}")
                    if not dry:
                        write_claim_flag(
                            session, "browser_done", still,
                            "browser_done claimed to close this tab, "
                            "but CDP /json/list still shows it.")
                else:
                    log(f"verify session={session}: OK closed[] "
                        f"verified by CDP ({len(claimed)} tabs)")
    except Exception as exc:
        log(f"hook error (fail-open): {exc}")
    print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
