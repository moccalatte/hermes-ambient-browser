#!/usr/bin/env python3
"""Tutup tab yatim Chrome Dre (CDP :9222) — v2 (R2-5, 2026-12-03).

Perubahan v2 (perbaikan P0 hook clear-tabs — hook pernah menutup tab Dre
dan tab kerja FB, 2026-12-03 21:20:02 + 21:24:04 WIB):

v1 menutup SEMUA tab page kecuali keep-list (hanya menyisakan 1 tab bila
semuanya akan tertutup). Itu yang membunuh tab kerja: tab sesi lain dan
tab Dre tidak bisa dibedakan dari tab yatim. v2 hanya menutup tab yang
TERBUKTI yatim, dan tidak pernah menutup:

1. Tab yang cocok keep-list (~/.config/browser-tools/keep-tabs.txt).
2. Tab baseline chrome://newtab/ (tab Dre; juga didaftarkan di keep-list).
3. Tab milik (own-tab) server MCP yang prosesnya MASIH HIDUP — dibaca
   dari STATE ~/.local/share/browser-tools/ambient-browser-tab.json
   (tabs{pid: tab} + seen{tab: pid}). Semua server yang hidup dilindungi,
   bukan hanya satu: beberapa server MCP bisa hidup bersamaan (§3.2).
4. Tab terakhir yang tersisa (menutupnya membuat Chrome quit — aturan
   2026-11-14).
5. Tab yang tidak bisa dibuktikan asalnya (bukan keep-list, bukan
   own-tab, bukan blank, dan pemiliknya tidak tercatat sudah mati).
   Tab tanpa atribusi bisa saja tab Dre — JANGAN ditutup. Ini sengaja:
   pembersihan tab CLI yang tak tercatat jadi TIDAK dilakukan di sini
   (perlu pencatatan tab oleh driver CLI — follow-up, lihat README).

Yang BOLEH ditutup (harus memenuhi semuanya):
- type=page, bukan keep-list, bukan chrome://newtab/;
- bukan own-tab server yang masih hidup; dan
- (a) pemiliknya tercatat di STATE (tabs/seen) dan pid pemiliknya
  SUDAH MATI, ATAU
  (b) URL-nya about:blank (blank hanya muncul dari jalur agen:
  /json/new atau _managed_tab MCP; Ctrl+T Dre membuka chrome://newtab/,
  bukan about:blank);
- dan sesudah penutupan masih tersisa >= 1 tab page.

Catatan sengaja: created[] saja TANPA pemilik mati TIDAK cukup untuk
menutup tab non-blank — server pemiliknya bisa masih hidup dan sesinya
bisa resume (tab itu masuk baseline turn berikut, dan after-hook
melindunginya). Tab yatim yang catatannya sudah ter-prune dan bukan
blank tidak ditutup di sini (limitasi yang sama seperti tab CLI).

v2 MENGHAPUS pembuatan tab blank pengganti (new_blank_tab): v1 membuat
blank baru dulu tiap kali tab terakhir akan ditutup — dan cron
chrome-health.sh (tiap 5 menit) memanggil script ini selagi ada marker
agen <30 menit, sehingga satu blank yatim ditukar blank baru tiap 5
menit (churn ID about:blank 21:28-21:38, terbukti dari chrome-health.log).
v2 tidak pernah membuat tab; bila hanya tersisa 1 tab, tidak ada yang
ditutup.

Kunci D44: bila kunci dipegang pemilik BUKAN "mcp" (mis. driver CLI
b3/b6) dan belum stale, script TIDAK menutup apa pun — tab driver CLI
tidak ada di STATE, jadi tanpa kunci ia bisa salah tertutup. Pemilik
"mcp" diizinkan (perlindungan own-tab sudah menangani sesi MCP).
--ignore-lock mengabaikan gate ini (pakai manual saja). Bila status
kunci tak bisa dibaca, TIDAK menutup apa pun (fail-safe).

Pemakai: hook clear-tabs-before-browser.py (pre_tool_call, tiap turn),
chrome-health.sh (cron 5 menit), plugin ambient-browser (session_end).
Semua pemakai mewarisi perlindungan yang sama karena logikanya di sini.

Fail-safe: CDP tak terjangkau / STATE tak terbaca -> tutup 0 tab,
cetak peringatan, exit 0 (hook tidak pernah diblokir). Format output
dipertahankan (baris "  CLOSE <id8> <url>" per tab yang ditutup) agar hook
yang menghitungnya tetap jalan.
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
LOCK_DIR = "/home/morph/workspace/d44-browser-lock"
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
    """dict/list dari file JSON, atau None bila tak ada / rusak."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _registry():
    """(own_live, dead_owner) dari STATE.

    own_live: tab yang dimiliki proses MCP yang masih hidup.
    dead_owner: tab yang pemiliknya (pid) sudah mati.
    None bila STATE tak terbaca (fail-safe: pemanggil tutup 0 tab).
    HYGIENE created_by_agent TIDAK dipakai untuk menutup: tanpa
    pemilik, tab non-blank tak bisa dibedakan dari tab Dre.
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
    """(boleh, alasan). Pakai helper D44 yang sama dengan MCP server.

    Kunci bebas -> boleh. Dipegang "mcp" -> boleh (own-tab yang
    melindungi sesi MCP). Dipegang pemilik lain yang belum stale ->
    JANGAN (tab driver itu tak ada di STATE). Tak terbaca -> JANGAN.
    """
    try:
        # H6 (R4-7): d44_browser_lock.py kini di tools/ (BASE/tools).
        sys.path.insert(0, os.path.join(BASE, "tools"))
        sys.path.insert(0, BASE)
        import d44_browser_lock
    except Exception as exc:
        return False, f"helper kunci tak bisa dimuat ({exc})"
    try:
        st = d44_browser_lock.status(LOCK_DIR)
    except Exception as exc:
        return False, f"status kunci gagal dibaca ({exc})"
    if not st.get("held"):
        return True, "kunci bebas"
    holder = st.get("holder") or ""
    owner = holder.split(None, 1)[0] if holder.split() else "?"
    if owner == "mcp":
        return True, f"kunci dipegang mcp ({holder[:60]})"
    if st.get("stale"):
        return True, f"kunci stale ({holder[:60]})"
    return False, f"kunci dipegang {holder[:80]}"


def decide(pages, keep_pats, own_live, dead_owner):
    """Pure: (to_close, kept, spared) dari daftar page CDP.

    pages: list dict {id, url}. kept: list (url, alasan).
    Aturan: lihat docstring modul. TIDAK PERNAH menutup tab terakhir.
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
            kept.append((url, "own-tab-server-hidup"))
        elif tid in dead_owner:
            to_close.append(t)
        elif url == "about:blank":
            to_close.append(t)
        else:
            kept.append((url, "tanpa-atribusi (bisa tab Dre)"))
    spared = None
    if to_close and len(pages) - len(to_close) < 1:
        # Semua page akan tertutup -> sisakan 1 (tanpa membuat tab baru).
        spared = to_close[0]
        to_close.remove(spared)
        kept.append((spared.get("url", ""), "spare-tab-terakhir"))
    return to_close, kept, spared


def close_target(tid):
    # /json/close: coba GET dulu (Chrome lama), lalu PUT bila ditolak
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
        print(f"kunci D44: {reason}")
        if not allowed:
            print("ditutup (0): kunci melarang pembersihan")
            return 0
    else:
        print("kunci D44: DIABAIKAN (--ignore-lock)")
    reg = _registry()
    if reg is None:
        print("PERINGATAN: STATE own-tab tak terbaca — menutup 0 tab (fail-safe)")
        return 0
    own_live, dead_owner = reg
    try:
        targets = get("/json/list")
    except Exception as exc:
        print(f"PERINGATAN: CDP tak terjangkau ({exc}) — menutup 0 tab")
        return 0
    pats = keep_patterns()
    pages = [t for t in targets if t.get("type") == "page"]
    to_close, kept, spared = decide(pages, pats, own_live, dead_owner)
    closed = []
    for t in to_close:
        url = t.get("url", "")
        if not dry:
            if not close_target(t["id"]):
                print("GAGAL tutup:", url[:80])
                continue
        closed.append((t["id"][:8], url))
    print("keep-list pola:", len(pats))
    print(f"dipertahankan ({len(kept)}):")
    for u, why in kept:
        print(f"  KEEP [{why}] {u[:110]}")
    if spared is not None:
        print("  SPARE tab terakhir (Chrome quit bila ditutup):",
              (spared.get("url", "") or "")[:110])
    print(f"ditutup ({len(closed)}):")
    for tid8, u in closed:
        print("  CLOSE", tid8, u[:110])
    return 0


if __name__ == "__main__":
    sys.exit(main())
