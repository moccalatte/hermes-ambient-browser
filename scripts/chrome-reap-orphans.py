#!/usr/bin/env python3
"""chrome-reap-orphans.py — auto-reap renderer Chrome yatim (Fase
Perbaikan W-D butir 25, MCP 1.4.4 era).

MASALAH (R13-D6, masih berlaku): tidak ada peta tab CDP <-> PID
renderer. Target.getTargets di Chrome 145 TIDAK punya field
processId (terbukti probe 2026-12-07: keys = attached,
browserContextId, canAccessOpener, parentFrameId, targetId, title,
type, url); cmdline renderer TIDAK memuat origin/URL (hanya
--renderer-client-id); SystemInfo.getProcessInfo memberi daftar
PID renderer tapi tanpa kaitan ke tab. Karena itu reap per-PID
TIDAK BOLEH ditebak dari umur / ukuran / CPU saja: sebuah renderer
tua + idle bisa jadi spare Chrome yang baru dipakai tab baru, atau
renderer tab Dre yang sedang di-background-kan.

DESAIN (dua lapis, fail-closed):
  Lapis 1 --check (AMAN, tanpa bunuh apa pun): sensus CDP /json/list
    vs SystemInfo.getProcessInfo vs ps by-role. Bila jumlah renderer
    halaman melebihi (frame + 1 spare) -> verdict "surplus-unmapped":
    LAPORKAN saja, jangan sebut PID kandidat (tanpa peta, PID mana
    pun bisa jadi tab hidup).
  Lapis 2 --reap (HANYA dengan peta): peta renderer->tab dari
    chrome://process-internals (mode --probe, tab milik script
    sendiri, ditutup lagi) atau --map-file. Reap HANYA bila peta
    LENGKAP (tidak ada renderer "unknown") dan kandidat lolos semua
    gate: type renderer di sysinfo DAN ps (bukan extension-process),
    tidak ada di peta live/spare, umur >600 dtk. Tanpa peta lengkap
    -> MENOLAK (exit 3). Default dry-run; --confirm baru SIGTERM,
    lalu verifikasi PID hilang.

Penempatan yang dipilih: cron per-jam mode --check dulu (observasi
+ log; tanpa kill), --reap hanya sesudah peta process-internals
tervalidasi live di Fase 2. Bukan hook post_tool_call: hook tidak
punya peta itu, dan kill yang salah sasaran di tengah turn agen
bisa mematikan tab Dre. JANGAN PERNAH reap: main browser
(--remote-debugging-port), extension-process (scraper!), GPU /
utility / network / storage / audio, atau page terakhir.

Run: python3 scripts/chrome-reap-orphans.py --check
     python3 scripts/chrome-reap-orphans.py --reap --map-file map.json [--confirm]
"""
import argparse
import base64
import json
import os
import secrets
import signal
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

CDP = "http://127.0.0.1:9222"
SPARE_ALLOWANCE = 1          # Chrome keeps ~1 spare renderer (R13)
MIN_AGE_S = 600              # never reap a renderer younger than 10 min
VERSION = "1.0.0"


# ---------------------------------------------------------------- pure core
def parse_etime(s):
    """ps etime [[dd-]HH:]MM:SS -> seconds (best-effort, -1 unknown)."""
    try:
        days = 0
        if "-" in s:
            d, s = s.split("-", 1)
            days = int(d)
        parts = [int(p) for p in s.split(":")]
        while len(parts) < 3:
            parts.insert(0, 0)
        h, m, sec = parts[-3:]
        return days * 86400 + h * 3600 + m * 60 + sec
    except Exception:
        return -1


def classify(pages, sysinfo_procs, ps_procs):
    """Pure: census -> report dict (never kills, never names a PID
    candidate without a map)."""
    page_targets = [t for t in pages if t.get("type") == "page"]
    iframes = [t for t in pages if t.get("type") == "iframe"]
    workers = [t for t in pages if t.get("type") == "service_worker"]
    frames = len(page_targets) + len(iframes)
    sys_renderers = {int(p["id"]) for p in (sysinfo_procs or [])
                     if p.get("type") == "renderer"}
    ps_by_pid = {int(p["pid"]): p for p in (ps_procs or [])}
    ext_pids = {pid for pid, p in ps_by_pid.items()
                if p.get("type") == "extension-process"}
    page_renderers = sorted(sys_renderers - ext_pids)
    expected_max = frames + SPARE_ALLOWANCE
    surplus = max(0, len(page_renderers) - expected_max)
    verdict = "clean" if surplus == 0 else "surplus-unmapped"
    return {
        "version": VERSION,
        "page_targets": len(page_targets),
        "iframes": len(iframes),
        "service_workers": len(workers),
        "frames": frames,
        "renderers_sysinfo": len(sys_renderers),
        "extension_renderers": len(sys_renderers & ext_pids),
        "page_renderers": len(page_renderers),
        "expected_max_page_renderers": expected_max,
        "spare_allowance": SPARE_ALLOWANCE,
        "surplus": surplus,
        "verdict": verdict,
        "note": ("no PID is named without a tab<->PID map: an old idle "
                 "renderer can be a spare Chrome just assigned to a new "
                 "tab, or a backgrounded live tab's renderer."),
    }


def decide_reap(report, page_renderers, ps_by_pid, proc_map):
    """Pure: with a COMPLETE map only, which PIDs may be reaped.

    proc_map: {"live": {pid_str: url}, "spare": [pid], "unknown": [pid]}.
    Refuses (returns ([], reason)) when the map is missing/incomplete
    or the census has no surplus. A candidate must be a page renderer
    (sysinfo), ps type "renderer" (not extension-process), absent from
    live+spare, and older than MIN_AGE_S.
    """
    if not isinstance(proc_map, dict):
        return [], "refused: no tab<->PID map (pass --map-file)"
    unknown = proc_map.get("unknown") or []
    if unknown:
        return [], f"refused: map incomplete ({len(unknown)} unknown renderer(s))"
    live = {int(p) for p in (proc_map.get("live") or {})}
    spare = {int(p) for p in (proc_map.get("spare") or [])}
    orphans = []
    for pid in page_renderers:
        if pid in live or pid in spare:
            continue
        ps = ps_by_pid.get(pid) or {}
        if ps.get("type") != "renderer":
            continue
        age = parse_etime(str(ps.get("etime") or ""))
        if age < 0 or age < MIN_AGE_S:
            continue
        orphans.append(pid)
    if not orphans:
        return [], "no reappable orphan (map complete, none found)"
    if report.get("surplus", 0) == 0:
        return [], "refused: census shows no surplus"
    return sorted(orphans), "ok"


# ------------------------------------------------------- live CDP/ps layer
def _get_json(path, timeout=5):
    with urllib.request.urlopen(CDP + path, timeout=timeout) as r:
        return json.load(r)


class _WS:
    """Minimal stdlib WebSocket client (same pattern as the hooks)."""

    def __init__(self, url, timeout=10.0):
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
        req = ("GET %s HTTP/1.1\r\nHost: %s:%s\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n"
               % (self.path, self.host, self.port, key))
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.f.read(1)
            if not chunk:
                raise ConnectionError("handshake: no response")
            head += chunk
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError("handshake failed")

    def _read_exact(self, n):
        data = b""
        while len(data) < n:
            chunk = self.f.read(n - len(data))
            if not chunk:
                raise ConnectionError("websocket closed mid-frame")
            data += chunk
        return data

    def send_text(self, payload):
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

    def recv_text(self):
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
            if op == 0x9:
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

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


def _cdp_call(ws_url, method, params=None, timeout=15.0):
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
        raise TimeoutError(f"CDP {method}: no reply")
    finally:
        ws.close()


def _cdp_eval(ws_url, expr, timeout=10.0):
    return _cdp_call(ws_url, "Runtime.evaluate",
                     {"expression": expr, "returnByValue": True},
                     timeout=timeout).get("result", {}).get("value")


def fetch_census():
    """Live census: (pages, sysinfo_procs, ps_procs). Raises on failure."""
    version = _get_json("/json/version")
    pages = _get_json("/json/list")
    ws_url = version.get("webSocketDebuggerUrl")
    if not ws_url:
        raise RuntimeError("CDP /json/version has no webSocketDebuggerUrl")
    res = _cdp_call(ws_url, "SystemInfo.getProcessInfo")
    sysinfo = res.get("processInfo", [])
    out = subprocess.run(["ps", "-eo", "pid,ppid,etime,rss,args"],
                         capture_output=True, text=True, timeout=15)
    ps_procs = []
    for line in out.stdout.splitlines()[1:]:
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        pid, ppid, etime, rss, args = parts
        if "/chrome" not in args and "chrome-linux" not in args:
            continue
        typ = "main"
        for tok in args.split():
            if tok.startswith("--type="):
                typ = tok.split("=", 1)[1]
                break
        if "--extension-process" in args:
            typ = "extension-process"
        ps_procs.append({"pid": int(pid), "ppid": int(ppid),
                         "etime": etime, "rss_kb": int(rss), "type": typ})
    return pages, sysinfo, ps_procs


def probe_map():
    """EXPERIMENTAL (validasi Fase 2): baca peta renderer<->tab dari
    chrome://process-internals di tab milik script sendiri (dibuat
    lalu ditutup lagi). Mengembalikan {"live", "spare", "unknown",
    "raw_text", "strategies"}. Bila DOM tidak memberi baris
    (pid, url) yang eksplisit, semua renderer masuk "unknown" dan
    --reap MENOLAK — tidak pernah menebak."""
    result = {"live": {}, "spare": [], "unknown": [], "raw_text": "",
              "strategies": []}
    try:
        pages, sysinfo, _ = fetch_census()
        renderers = sorted({int(p["id"]) for p in sysinfo
                            if p.get("type") == "renderer"})
        result["unknown"] = renderers
        version = _get_json("/json/version")
        ws_url = version["webSocketDebuggerUrl"]
        # Buka tab probe sendiri via /json/new, navigasi, baca, tutup.
        with urllib.request.urlopen(
                CDP + "/json/new?chrome://process-internals/",
                timeout=10) as r:
            tab = json.load(r)
        tab_ws = tab["webSocketDebuggerUrl"]
        tab_id = tab["id"]
        try:
            time.sleep(3.0)
            _cdp_call(tab_ws, "Page.enable")
            text = _cdp_eval(
                tab_ws, "document.body ? document.body.innerText : ''",
                timeout=10.0) or ""
            result["raw_text"] = text[:2000]
            # Strategi 1: baris tabel (tr > td) berisi angka pid + URL.
            rows = _cdp_eval(
                tab_ws,
                """[...document.querySelectorAll('tr')].map(tr =>
                    [...tr.querySelectorAll('td')].map(td => td.innerText).join('|')).join('\\n')""",
                timeout=10.0) or ""
            result["strategies"].append({"name": "table-rows",
                                         "rows_found": rows.count("\n") + (1 if rows else 0)})
            import re as _re
            for line in rows.splitlines():
                m = _re.search(r"\b(\d{4,7})\b.*?(https?://\S+|chrome://\S+)", line)
                if m:
                    pid = int(m.group(1))
                    if pid in renderers and pid not in result["live"]:
                        result["live"][str(pid)] = m.group(2)
                        result["unknown"] = [p for p in result["unknown"] if p != pid]
        finally:
            try:
                req = urllib.request.Request(CDP + "/json/close/" + tab_id,
                                             method="PUT")
                urllib.request.urlopen(req, timeout=5).read()
            except Exception:
                pass
    except Exception as exc:
        result["error"] = str(exc)
    return result


def reap_pids(pids, confirm, ps_procs):
    """SIGTERM each pid (confirm only), verify gone after 5 s."""
    results = []
    for pid in pids:
        entry = {"pid": pid, "signalled": False, "gone": False}
        if not confirm:
            results.append(entry)
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            entry["signalled"] = True
        except ProcessLookupError:
            entry["gone"] = True
            results.append(entry)
            continue
        except Exception as exc:
            entry["error"] = str(exc)
            results.append(entry)
            continue
        time.sleep(5.0)
        try:
            os.kill(pid, 0)
            entry["gone"] = False
        except ProcessLookupError:
            entry["gone"] = True
        except PermissionError:
            entry["gone"] = False
        results.append(entry)
    return results


def main(argv=None):
    ap = argparse.ArgumentParser(description="Chrome orphan-renderer census/reap")
    ap.add_argument("--check", action="store_true", help="census only (default)")
    ap.add_argument("--probe", action="store_true", help="probe process-internals map")
    ap.add_argument("--reap", action="store_true", help="reap with a map")
    ap.add_argument("--map-file", help="JSON map from --probe")
    ap.add_argument("--confirm", action="store_true",
                    help="actually SIGTERM (without it: dry-run list only)")
    args = ap.parse_args(argv)
    if args.probe:
        print(json.dumps(probe_map(), indent=1, ensure_ascii=False))
        return 0
    if args.reap:
        if not args.map_file:
            print("REFUSED: --reap needs --map-file (no map, no reap)",
                  file=sys.stderr)
            return 3
        try:
            proc_map = json.loads(Path(args.map_file).read_text())
        except Exception as exc:
            print(f"REFUSED: cannot read map file: {exc}", file=sys.stderr)
            return 3
        pages, sysinfo, ps_procs = fetch_census()
        report = classify(pages, sysinfo, ps_procs)
        page_renderers = sorted(
            {int(p["id"]) for p in sysinfo if p.get("type") == "renderer"}
            - {int(p["pid"]) for p in ps_procs
               if p.get("type") == "extension-process"})
        ps_by_pid = {int(p["pid"]): p for p in ps_procs}
        orphans, reason = decide_reap(report, page_renderers, ps_by_pid, proc_map)
        print(json.dumps({"report": report, "orphans": orphans,
                          "reason": reason, "confirm": args.confirm},
                         indent=1, ensure_ascii=False))
        if not orphans:
            return 0 if reason.startswith("no reappable") else 3
        results = reap_pids(orphans, args.confirm, ps_procs)
        print(json.dumps({"reaped": results}, indent=1))
        if args.confirm and not all(r.get("gone") for r in results):
            return 1
        return 0
    # --check (default)
    pages, sysinfo, ps_procs = fetch_census()
    report = classify(pages, sysinfo, ps_procs)
    print(json.dumps(report, indent=1, ensure_ascii=False))
    return 0 if report["verdict"] == "clean" else 2


if __name__ == "__main__":
    sys.exit(main())
