#!/usr/bin/env python3
"""Hermes hook: penegak "SESUDAH" tab browser untuk profil Mayo (D44-tab-close).

Menutup tab milik agen walau agen tidak pernah memanggil browser_done,
walau turn berakhir karena timeout/kill graceful — sejauh lapisan hook
bisa mengamati. Tidak bergantung pada agen, tidak bergantung pada proses
server MCP (yang live-nya SATU untuk semua sesi, D43).

Event (registrasi di config.yaml Mayo + allowlist Mayo, fase 2):
- post_tool_call, matcher mcp__ambient_browser__browser_done
  (verifikasi klaim closed[] dari browser_done terhadap CDP live,
  lalu tutup sisa tab agen yang lolos).
- on_session_end (tanpa matcher — matcher hanya berlaku untuk event
  tool): tutup sisa tab agen di akhir tiap turn.

Cara kerja (diff-close terhadap snapshot hook SEBELUM):
- Hook SEBELUM (clear-tabs-before-browser.py, pre_tool_call) menulis
  snapshot tab per turn ke ~/.local/share/browser-tools/hook-snapshots/
  <session_id>__<turn_id>.json SEBELUM membersihkan. Hook ini membaca
  snapshot itu sebagai baseline: tab live yang TIDAK ada di baseline
  adalah tab yang muncul selama turn agen -> kandidat tutup.
- R5-A1 (P0, 2026-12-04): kandidat TIDAK lagi ditutup mentah-mentah.
  Ronde 4 membuktikan diff-close mentah membunuh tab lintas sesi:
  sesi local-70890b... (R4-3b inv 1) menutup tab 'https://x.com/home'
  milik sesi lain (R4-2b, pid 440752) pada 04:01:08Z + 04:03:39Z —
  asumsi R3-5 §7.3 ("vektor klaim-basi mengering sendiri") TERBUKTI
  SALAH untuk hook ini. Sekarang tiap kandidat harus TERATRIBUSI ke
  pemilik agen yang MATI sebelum ditutup, lewat dua sinyal yang sama
  dengan diskriminator MCP v1.4.0 (R3-5):
  (a) openerId via CDP Target.getTargets (websocket stdlib, pola yang
      sama dengan ambient-browser-mcp.py _target_openers dan
      browser-tab-cleanup-hook.py _WS);
  (b) registry MCP di STATE ambient-browser-tab.json (tabs{pid: own tab},
      seen{tid: pid}, created[]) + hygiene created_by_agent.
  Aturan (decide_closes, murni + teruji): tutup HANYA own tab yang
  pemilik pid-nya mati, anak-klik dari own tab yang pemiliknya mati,
  atau tab created[] tanpa rekaman pid yang openernya None. Semua yang
  lain SPARE: own tab / anak-klik / klaim seen{} milik proses yang
  MASIH HIDUP, tab yang openernya bukan own tab agen, dan tab tanpa
  atribusi apa pun (opener None + tanpa rekaman STATE). Arah gagal:
  leak, never kill — sama seperti R3-5.
- TIDAK PERNAH menutup: tab di baseline, tab yang cocok keep-list
  ~/.config/browser-tools/keep-tabs.txt, tab page TERAKHIR (menutupnya
  membuat Chrome quit — aturan 2026-11-14).
- Bila tidak ada snapshot untuk (session, turn) ini -> NO-OP + log.
  Alasan: tanpa baseline hook tidak bisa membedakan tab agen dari tab
  Dre. (Fallback ke file hygiene MCP TIDAK dipakai: file itu stale
  menurut notes-d43.md §12 dan ditulis ulang tiap proses MCP.)
- Bila sinyal opener tak terbaca (Target.getTargets gagal) -> mode
  degraded: hanya own tab rekaman-STATE yang pemiliknya mati yang
  boleh tutup; sisanya spare + log. Bila STATE/hygiene tak terbaca ->
  tidak ada yang ditutup (atribusi tak diketahui = jangan bunuh).
- Verifikasi: sesudah menutup, baca /json/list lagi; yang masih hidup
  dilaporkan sebagai still_open (bukan klaim sukses).

Batas jujur (bukan kegagalan implementasi — batas lapisan hook):
- SIGKILL pada worker (kill -9 / timeout yang membunuh proses) tidak
  bisa diamati hook in-process apa pun: on_session_end hanya fire pada
  akhir turn yang graceful + jalur shutdown. Sisa dari kasus itu
  ditangkap turn browser BERIKUTNYA oleh hook SEBELUM (tutup non-keep)
  + oleh exit diff-close / orphan sweep MCP v1.3.5.
- Tab yang dibuka DARI tab agen oleh apa pun selain klik agen (mis.
  Dre mengklik link di DALAM tab agen — yang tidak pernah ia lakukan;
  tab itu eksklusif sesi) tak bisa dibedakan dari klik agen — batas
  yang sama dengan diskriminator MCP v1.4.0 (R3-5 §2 header).
- Dua sesi yang memakai SATU proses server MCP yang sama berbagi satu
  own tab: hook tidak bisa membedakan anak-klik sesi A dari sesi B di
  dalam server itu (keduanya opener == own tab yang sama). Yang hook
  jamin: tidak pernah menutup tab milik proses yang MASIH HIDUP, dan
  tidak pernah menutup tab tanpa atribusi. Sisa yatim dari server yang
  sudah mati ditutup sebagai orphan (tugas backstop hook ini).
- openerId hanya bermakna selama tab pembuka MASIH HIDUP (terbukti
  live R5-A1 2026-12-04 07:44Z: anak-klik yang tab pembukanya sudah
  ditutup cron melaporkan openerId None — anak itu menjadi
  unattributed dan di-spare). Jadi aturan opener-orphan hanya jalan
  bila own tab pemilik-mati itu masih terbuka saat hook membaca
  Target.getTargets; bila sudah tertutup duluan (oleh cron / MCP),
  anaknya bocor (leak) — bukan dibunuh. Ini batas sinyal Chrome,
  bukan batas hook: MCP _opener_veto punya sifat yang sama.
- v1.2 (Fase Perbaikan W-D butir 23, 2026-12-07): batas di atas
  DITUTUP untuk jendela sesi yang sama — MCP v1.4.4 kini merekam
  tautan opener→anak yang TERBUKTI (opener == own tab saat
  _tidy_tabs mengklaim) ke STATE "opener_links", dan hook ini
  membaca tautan itu sebagai bukti pengganti sinyal live: aturan
  baru "opener-orphan-link" menutup anak-klik bila tautannya
  menyebut own tab milik pid yang MATI, URL tab masih sama seperti
  saat tautan dicatat (tab yang sudah dinavigasi ulang mungkin
  tab Dre sekarang), dan tautan berumur <24 jam. Tanpa tautan,
  URL berubah, atau tautan kedaluwarsa -> tetap spare (leak).
  Tautan TIDAK menembus baseline: anak yang sudah masuk snapshot
  sesi berikutnya tetap milik sesi itu (aturan Dre) — jendela
  tautan adalah sesi yang sama, sesudah pembukanya mati duluan.

Fail-open: semua error ditelan, selalu exit 0, stdout selalu JSON "{}".
Mode test: session_id diawali "test-" (dipakai `hermes hooks test`)
-> dry-run saja: hitung + log, tidak menutup apa pun, tidak menulis
flag klaim.

Log audit: ~/.local/share/browser-tools/hook-tab-after.log
Flag klaim (dibaca mayo-tab-claim-guard.py, pre_llm_call):
  ~/.local/share/browser-tools/claim-flags/<session_id>.json
Baris tutup/ringkasan diakhiri "hook=v1.1" supaya dari log saja
terlihat kode baru sudah aktif (pola clear-tabs-before-browser v2.5).

M2 (Perbaikan Lanjutan B2f — KANDIDAT, belum deploy): sesudah diff-close,
event on_session_end juga menjalankan catch-up guard klaim
(_run_claim_catchup -> mayo-tab-claim-guard.catchup_check): menilai ulang
klaim umum atas pesan asisten terakhir dari state.db (mode=ro), untuk
turn yang post_llm_call-nya hilang (anomali B2e: on_session_end terbukti
fire saat post_llm_call hilang). Guard TIDAK didaftarkan sendiri untuk
on_session_end — sengaja menumpang event ini yang sudah terdaftar +
terbukti fire, supaya M2 tidak punya permukaan gagal-diam baru. Bila
file guard tak ada / gagal dimuat, catch-up dilewati (fail-open) dan
diff-close tetap jalan.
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
    """Kunci snapshot per (sesi, turn) — SAMA dengan clear-tabs-before-browser.py
    (D44-F3). turn_id Hermes "{session}:{task}:{rand8}" (~150 karakter)
    terpotong safe_id() 120 karakter sehingga semua turn satu sesi
    bertabrakan; hash SHA-1 12 hex dari turn utuh menjaga perbedaan antar
    turn, turn yang sama -> kunci yang sama. WAJIB identik dengan rumus
    hook SEBELUM, atau snapshot baseline tidak ketemu."""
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
    """Live page targets dari CDP; [] bila CDP tak terjangkau (fail-open)."""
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
# --- _WS dan browser-tab-cleanup-hook.py _WS: hook ini jalan di
# --- interpreter sistem tanpa dependensi, jadi klien disalin ke dalam
# --- file (bukan diimpor) supaya tidak ada permukaan gagal baru. ---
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

    R5-A1: cerminan MCP v1.4.0 _target_openers (R3-5). Tab yang Chrome
    buka DARI tab lain melaporkan openerId == id tab pembukanya; tab
    yang dibuka lewat Ctrl+T / ketik URL / /json/new melaporkan
    openerId None. Returns None bila fetch CDP gagal — pemanggil WAJIB
    masuk mode degraded (jangan tutup atas diff-baseline saja; itu
    persis pembunuhan R4-3b). Fetch gagal tidak pernah crash.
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
    """Registry atribusi MCP (STATE + hygiene), best-effort.

    Returns (registry, ok). registry = {"tabs_by_pid": {pid_str: tid},
    "seen": {tid: pid}, "created": set(tid), "hygiene_created": set(tid),
    "opener_links": {tid: {"opener", "url", "ts"}} (v1.2).
    "tabs" = own tab tiap proses server MCP; "seen" = tab yang diklaim
    tiap proses; "created" = semua own tab yang pernah dibuat server
    (hanya ditulis MCP saat membuat own tab — tab Dre tidak pernah
    masuk sini); "hygiene_created" = created_by_agent dari hygiene.
    ok=False bila salah satu file tak terbaca (bacaan robek karena
    ditulis bersamaan / hilang) — pemanggil lalu menganggap atribusi
    tak diketahui (fail-safe: spare). Tidak pernah raise, tidak
    memakai lock (hanya baca; bacaan robek -> JSON error -> ok=False).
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
    """Snapshot hook SEBELUM untuk (session, turn) ini.

    Returns (baseline_ids:set, source:str) atau (None, reason:str).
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
    """True bila tautan opener-link berumur <24 jam (v1.2)."""
    try:
        ts = datetime.fromisoformat(str((link or {}).get("ts") or "").replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - ts).total_seconds()
        return 0 <= age <= 24 * 3600
    except Exception:
        return False


def decide_closes(live_pages: list, baseline_ids: set, keep_pats: list,
                  openers: dict | None = None, registry: dict | None = None):
    """Pure: tab mana yang boleh ditutup — sadar-sesi (R5-A1).

    Returns (to_close, spared_url_or_None, kept_urls, reasons) dengan
    reasons = {tab id: "close:<aturan>" / "spare:<aturan>"} untuk tiap
    kandidat non-baseline non-keep (jejak audit; tab baseline/keep
    bukan kandidat dan tidak membawa reason).

    Kandidat menutup HANYA bila teratribusi ke pemilik agen yang MATI
    (leak, never kill — arah R3-5, diterapkan ke hook):
      close own-tab-orphan: tab adalah own tab rekaman-STATE yang
          pid pemiliknya mati;
      close opener-orphan: opener tab adalah own tab rekaman-STATE
          yang pid pemiliknya mati (anak-klik sesi yang sudah mati);
      close seen-orphan: (dihapus — tersubsumsi opener-orphan: bila
          opener adalah own tab pemilik-mati, aturan opener-orphan
          sudah menutupnya; bila own tab pemilik itu sudah tertutup +
          ter-prune dari tabs{}, tidak ada sumber yang bisa membuktikan
          opener itu — anaknya spare, arah yang sama dengan veto
          opener MCP _opener_veto untuk pemilik yang rekamannya hilang);
      close created-orphan: tab ada di STATE created[] / hygiene
          created_by_agent, tanpa rekaman pid sama sekali, opener
          None (own tab yang rekaman pid-nya ter-prune — dibuat agen
          berdasarkan konstruksi, bukan tab Dre);
      close opener-orphan-link (v1.2): tautan persisten STATE
          "opener_links" menyebut tab ini anak-klik dari own tab
          milik pid yang MATI, URL tab masih sama seperti saat
          tautan dicatat, tautan <24 jam — bukti pengganti sinyal
          opener live yang sudah hilang karena pembukanya tertutup
          duluan;
      close own-tab-orphan-degraded: sinyal opener tak terbaca —
          hanya aturan STATE-only di atas yang masih jalan, sisanya
          spare.
    Yang lain SPARE (tidak pernah ditutup):
      baseline / keep-list / last-page (aturan lama, dipertahankan);
      spare own-tab-live: tab adalah own tab proses MCP yang MASIH
          HIDUP (tab kerja sesi lain — korban R4-3b);
      spare opener-live: opener tab adalah own tab proses yang MASIH
          HIDUP (anak-klik sesi lain yang masih jalan);
      spare seen-live: tab diklaim STATE seen{} oleh pid yang MASIH
          HIDUP (server itu yang berhak membersihkannya);
      spare opener-not-agent: opener adalah tab yang bukan own tab
          agen mana pun (dibuka dari tab Dre / tab non-agen);
      spare unattributed: opener None dan tanpa rekaman STATE apa pun
          (Ctrl+T / ketik URL Dre, /json/new dari tool lain);
      spare seen-opener-mismatch: pemilik seen{} mati tapi opener
          BUKAN own tab pemilik itu (klaim basi v1.3.9 — leak);
      spare opener-unknown: sinyal opener tak terbaca dan tab bukan
          own tab pemilik-mati (mode degraded).

    openers=None berarti Target.getTargets gagal (degraded).
    registry=None berarti STATE/hygiene tak terbaca (degraded): tanpa
    registry tak ada aturan tutup yang bisa jalan, jadi tidak ada yang
    ditutup. Defaults (None/None) = mode paling aman: tidak menutup
    apa pun — pemanggil WAJIB mengisi keduanya dari sinyal live.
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
        # --- spare: pemilik hidup (tab sesi lain / sesi sendiri yang
        # --- masih jalan — server itu yang berhak membersihkannya). ---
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
        # --- v1.2: tautan opener persisten — pembuka sudah mati duluan,
        # --- tapi MCP merekam buktinya saat pembuka masih hidup. Aturan
        # --- ini jalan di mode normal MAUPUN degraded (buktinya dari
        # --- STATE, bukan sinyal live). ---
        link = links.get(tid) or {}
        if (isinstance(link, dict) and link.get("opener") in own_dead
                and link.get("url") == url and _link_fresh(link)):
            candidates.append((t, "close:opener-orphan-link"))
            reasons[tid] = "close:opener-orphan-link"
            continue
        # --- degraded: sinyal opener mati — hanya aturan STATE-only. ---
        if not openers_known:
            if tid in own_dead:
                candidates.append((t, "close:own-tab-orphan-degraded"))
                reasons[tid] = "close:own-tab-orphan-degraded"
            else:
                reasons[tid] = "spare:opener-unknown"
                kept.append(url)
            continue
        # --- tutup: yatim pemilik-mati, terverifikasi opener. ---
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
        # --- spare: tidak teratribusi ke pemilik agen mana pun. ---
        if opener is not None:
            reasons[tid] = "spare:opener-not-agent"
        elif owner is not None:
            reasons[tid] = "spare:seen-opener-mismatch"
        else:
            reasons[tid] = "spare:unattributed"
        kept.append(url)
    # Last-page guard (aturan lama, dipertahankan): jangan pernah
    # menutup page terakhir — Chrome quit bila itu terjadi.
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
    """Ambil dict terdalam dari hasil tool browser_done.

    D44-K5-live (terbukti dari state.db read-only sesi b2b-f3k5): hasil
    MCP TIDAK sampai sebagai JSON telanjang — ia dibungkus envelope
    <untrusted_tool_result source="..."> + preamble, dan di dalamnya
    {"result": "<string JSON _ok dict>"} (dua lapis JSON). json.loads
    sekali gagal sehingga parse_claimed_closed selalu None dan verifikasi
    closed[] live SELALU dilewati (4/4 post_tool_call sesi b2b-f3k5).
    Fungsi ini melepas envelope lalu mem-parse sampai dua lapis; bentuk
    lama (JSON telanjang / dict) tetap diterima. Return dict atau None.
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
    # Preamble kepercayaan ("The following content was retrieved...") di
    # dalam envelope mendahului JSON — mulai parse dari '{' pertama.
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
    """Ambil klaim closed[] dari hasil browser_done (str JSON / dict /
    string terbungkus envelope <untrusted_tool_result>).

    Returns list klaim (id/URL/judul) atau None bila tak bisa diparse.
    """
    data = _unwrap_result_text(result)
    if not isinstance(data, dict):
        return None
    closed = data.get("closed")
    if isinstance(closed, list):
        return [str(c) for c in closed]
    return None


def verify_claimed(claimed: list, live_pages: list) -> list:
    """Klaim closed[] mana yang MASIH hidup di CDP (jejak-vs-jawaban).

    Cocokkan per entri klaim terhadap id / URL / judul tab live.
    Returns daftar klaim yang masih terbuka (kosong = terverifikasi).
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
    """Satu pass diff-close. Returns ringkasan; tidak pernah raise."""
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
    # R5-A1: sinyal atribusi — peta opener (CDP) + registry MCP (STATE).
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
    # Verifikasi pasca-tutup (bukan klaim niat).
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
    """M2 (B2f): catch-up guard klaim di on_session_end.

    Memuat mayo-tab-claim-guard.py (file yang sama dengan deploy live,
    di direktori yang sama) lalu memanggil catchup_check(). Selalu
    fail-open: error apa pun dicatat di log hook ini, diff-close tidak
    terganggu, exit tetap 0. Env MAYO_CLAIM_GUARD_FILE hanya untuk tes.
    """
    try:
        import importlib.util
        guard_path = os.environ.get(
            "MAYO_CLAIM_GUARD_FILE",
            str(Path(__file__).resolve().parent / "mayo-tab-claim-guard.py"))
        spec = importlib.util.spec_from_file_location(
            "mayo_tab_claim_guard", guard_path)
        if spec is None or spec.loader is None:
            log(f"catchup session={session}: guard module tidak bisa "
                f"dimuat ({guard_path}) — dilewati")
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
        # Pengaman ganda: post_tool_call hanya untuk browser_done.
        if event == "post_tool_call" and tool not in BROWSER_DONE_NAMES:
            print("{}")
            return 0
        out = close_leftovers(session, turn, dry)
        # M2 (B2f): catch-up guard klaim — hanya on_session_end, sesudah
        # diff-close. post_tool_call tidak menjalankan catch-up (klaim
        # browser_done sudah diverifikasi di bawah via CDP).
        if event == "on_session_end":
            _run_claim_catchup(session, turn, dry)
        # Verifikasi klaim closed[] browser_done terhadap CDP live.
        if event == "post_tool_call" and tool in BROWSER_DONE_NAMES:
            claimed = parse_claimed_closed(extra.get("result"))
            if claimed is None:
                log(f"verify session={session}: result browser_done tak bisa "
                    f"diparse (bukan JSON closed[]) — verifikasi dilewati")
            else:
                live = _list_pages()
                still = verify_claimed(claimed, live)
                if still:
                    log(f"verify session={session}: MISMATCH klaim closed[] "
                        f"vs CDP — masih terbuka: {still}")
                    if not dry:
                        write_claim_flag(
                            session, "browser_done", still,
                            "browser_done mengklaim menutup tab ini, "
                            "tetapi CDP /json/list masih menampilkannya.")
                else:
                    log(f"verify session={session}: OK closed[] "
                        f"terverifikasi CDP ({len(claimed)} tab)")
    except Exception as exc:
        log(f"hook error (fail-open): {exc}")
    print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
