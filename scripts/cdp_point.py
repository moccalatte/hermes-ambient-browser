#!/usr/bin/env python3
"""cdp_point.py — koordinat LAYAR dari elemen halaman Chrome Dre (CDP read-only).

MASALAH yang dipecahkan: getBoundingClientRect() menghasilkan koordinat
VIEWPORT (relatif ke area halaman), BUKAN koordinat layar. xdotool butuh
koordinat LAYAR. Chrome Dre adalah jendela FLOATING (bukan fullscreen):
posisi + tinggi UI browser harus ditambahkan. Memakai rect mentah sebagai
koordinat layar meleset ~560px ke kiri + ~185px ke atas (terbukti live
2026-11-14: klik mendarat di wallpaper, scroll 100x tidak menggerakkan
halaman karena mouse di luar jendela).

Rumus (dihitung live tiap panggilan — jendela bisa dipindah Dre):
  screen_x = window.screenX + (outerWidth - innerWidth)/2 + rect.x
  screen_y = window.screenY + (outerHeight - innerHeight) + rect.y
  (2026-11-14: screenX=560, screenY=42, outer 945x1033, inner 945x890
   -> offset x +560, offset y +185; devicePixelRatio 1, jadi CSS px == px
   layar. Bila Dre maximize jendela, rumusnya tetap benar.)

Pakai:
  cdp_point.py "<css-selector>"   -> tengah KOTAK BARIS PERTAMA elemen
                                     pertama (getClientRects()[0] — untuk
                                     link yang membungkus 2 baris, tengah
                                     getBoundingClientRect bisa jatuh di
                                     luar elemen), cetak "X Y"
  cdp_point.py --expr "<js>"      -> JS harus kembalikan {x, y} viewport,
                                     cetak "X Y" (sudah dikoreksi)
  cdp_point.py --eval "<js>"      -> cetak nilai mentah (JSON) — untuk
                                     baca scrollY, metrik, dsb.
  Semua mode HANYA BACA (Runtime.evaluate). Klik/scroll/ketik tetap via
  human_input.py / computer_use — JANGAN via CDP.

Exit: 0 OK; 1 CDP tidak terjangkau / elemen tidak ketemu; 2 elemen di luar
viewport terlihat (scroll dulu dengan human_input.py, lalu panggil lagi).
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
        sys.exit(f"error: CDP :9222 tidak terjangkau: {e}")
    if not pages:
        sys.exit("error: tidak ada tab page di Chrome")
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
        sys.exit(f"error: CDP evaluate gagal: {e}")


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
              " if (!rs.length) return {error: 'elemen tanpa kotak terlihat'};"
              " const r = rs[0]; %s"
              " const cx = r.x + r.width / 2, cy = r.y + r.height / 2;"
              " if (cx < 0 || cy < 0 || cx > window.innerWidth || cy > window.innerHeight)"
              " return {error: 'elemen di luar viewport terlihat — scroll dulu'};"
              " return {x: Math.round(ox + cx), y: Math.round(oy + cy)}; })()"
              % (json.dumps(sel), json.dumps("elemen tidak ketemu: " + sel),
                 OFFSET_JS))
        v = run(js)
    elif len(argv) == 3 and argv[1] == "--expr":
        js = ("(() => { const p = (%s); %s"
              " if (p.x < 0 || p.y < 0 || p.x > window.innerWidth || p.y > window.innerHeight)"
              " return {error: 'titik di luar viewport terlihat — scroll dulu'};"
              " return {x: Math.round(ox + p.x), y: Math.round(oy + p.y)}; })()"
              % (argv[2], OFFSET_JS))
        v = run(js)
    elif len(argv) == 3 and argv[1] == "--eval":
        v = run(argv[2])
        print(json.dumps(v, ensure_ascii=False))
        return 0
    else:
        print(__doc__.split("Pakai:")[0].strip())
        print("Pakai: cdp_point.py \"<css-selector>\" | --expr \"<js {x,y}>\" | --eval \"<js>\"")
        return 2
    if isinstance(v, dict) and "error" in v:
        print("error:", v["error"])
        return 2 if "di luar viewport" in v["error"] else 1
    print(f"{v['x']} {v['y']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
