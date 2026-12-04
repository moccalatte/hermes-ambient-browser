#!/usr/bin/env python3
"""human_input.py — OS-level input that mimics a human.

Why it exists: bot detection scores the *physics* of input (entropy,
rhythm). Injected CDP clicks (Runtime.evaluate el.click() /
window.scrollTo) almost always fail entropy checks and leave runtime
traces. Input must go through the OS mouse/keyboard (X11/XTest via
xdotool). This script replaces straight-line `xdotool mousemove` +
uniform `type` with human-like movement and typing.

Commands:
  move X Y [--click] [--button 1] [--hover-ms 140] [--no-overshoot]
           [--speed 1.0] [--zigzag] [--double] [--target-w 48]
      Move the mouse from its current position to (X, Y) along a
      multi-node spline-like path (chained cubic Beziers, 12-60 steps,
      ease-in-out, Fitts's-law timing), sometimes overshooting then
      correcting, hovering ~140 ms, then clicking with --click.
      --double clicks twice with a human gap (90-260 ms).
      --speed scales the total time (0.5 = faster, 2.0 = slower).
  wander [--speed 1.0] [--zigzag]
      Move to a random point on screen, like a human glancing around.
      No click. Useful to keep a session looking alive.
  scroll <up|down> [N] [--min-ms 25] [--max-ms 60]
      Wheel events via xdotool click 4/5, in bursts of 2-5 clicks with
      shrinking gaps (inertia) + jitter. NOT window.scrollTo.
  type <text...> [--mean-ms 75] [--sd-ms 22] [--typo-rate 0.0]
      Type per character with Gaussian gaps; extra pause after
      punctuation; occasional "thinking" pause. Newline = Return key.
      --typo-rate (e.g. 0.02) occasionally types a wrong letter, then
      BackSpace, then the right one. Off by default — never use it for
      passwords or URLs.
  key <keys...> [--gap-ms 120]
      Press keys via `xdotool key` — keyboard navigation (Tab, Return,
      Escape, arrows, Page_Up/Page_Down, Home/End, F1-F12, ctrl+l, ...).
      The last rung of the fallback ladder: when the mouse cannot reach
      something, Tab to it and press Return. Keys are validated against
      an allowlist first — anything else is refused, never passed
      through to xdotool. Small human gaps between keys.
  where
      Print the current mouse position (x y).
  --dry-run  (with move/scroll/type/wander) — compute + print the plan,
      do NOT move anything. For testing without disturbing the desktop.
  --version — print the version and exit.

Movement model (v1.1.0): paths are chained cubic Beziers through 1-2
intermediate waypoints on longer moves (spline-like, inspired by
sarperavci/human_mouse — but stdlib-only, no numpy/scipy/pyautogui),
with perpendicular jitter and occasional zigzag. Timing follows
Fitts's law (MT = a + b*log2(D/W + 1), as in ghost-cursor): longer
moves and smaller targets take longer, like a real hand.

Usage rule: use CDP only for READING (navigate tabs, read the DOM, get
element coordinates). All clicks / scrolls / typing must go through
this script (or another OS-level input tool). Never el.click() /
window.scrollTo / Input.dispatchMouseEvent via CDP.

Coordinates (X, Y) are SCREEN coordinates — from a screenshot/vision
pass or a CDP helper that corrects for the window offset. Do NOT use
raw getBoundingClientRect (those are viewport coordinates — off by the
window's position when the window is floating).

One process at a time: move/scroll/type/wander/key take
/tmp/human_input.lock (max 120 s) so two agents do not drive the same
mouse at once and mix their paths. where + --dry-run do not lock.

Display defaults to :1 and can be overridden with the DISPLAY
environment variable.
"""
import argparse
import fcntl
import math
import random
import string
import subprocess
import sys
import time

__version__ = "1.2.0"

DISPLAY = ":1"
LOCK_PATH = "/tmp/human_input.lock"
LOCK_TIMEOUT_S = 120
BUTTON_UP = "4"    # xdotool click 4 = scroll up
BUTTON_DOWN = "5"  # xdotool click 5 = scroll down
PUNCT = set(".,!?;:)")


def _env():
    import os
    env = dict(os.environ)
    env.setdefault("DISPLAY", DISPLAY)
    return env


def acquire_lock():
    """Lock the mouse for one process (blocking, max LOCK_TIMEOUT_S).
    Returns the fd to hold until done; None for --dry-run."""
    import os
    fd = os.open(LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.time() + LOCK_TIMEOUT_S
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.time() >= deadline:
                os.close(fd)
                sys.exit("error: mouse is busy (held by another process) "
                         f"(>{LOCK_TIMEOUT_S}s) — try again")
            time.sleep(0.1)


def release_lock(fd):
    import os
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def run_xdotool(args, dry=False):
    if dry:
        print("[dry-run] xdotool", " ".join(args))
        return ""
    try:
        r = subprocess.run(["xdotool"] + args, env=_env(),
                           capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        sys.exit("error: xdotool not found")
    if r.returncode != 0:
        sys.exit(f"error: xdotool {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def screen_size():
    out = run_xdotool(["getdisplaygeometry"])
    w, h = out.split()
    return int(w), int(h)


def get_mouse():
    out = run_xdotool(["getmouselocation", "--shell"])
    d = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    return int(d["X"]), int(d["Y"])


def clamp_point(x, y):
    w, h = screen_size()
    return max(0, min(w - 1, int(round(x)))), max(0, min(h - 1, int(round(y))))


def smoothstep(t):
    return t * t * (3 - 2 * t)


def bezier(p0, p1, p2, p3, t):
    u = 1 - t
    x = u**3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t**3 * p3[0]
    y = u**3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t**3 * p3[1]
    return x, y


def fitts_time(dist, target_w=48):
    """Fitts's-law movement time in seconds: MT = a + b*log2(D/W + 1).

    Longer moves and smaller targets take longer, like a real hand.
    a=0.08, b=0.18: D=100/W=48 -> ~0.37s, D=800 -> ~0.83s, D=1500 -> ~0.98s.
    """
    return 0.08 + 0.18 * math.log2(dist / max(1, target_w) + 1)


def _bezier_segment(p0, p3, rng, total_seg, steps):
    """One cubic-Bezier leg of a path. Pure math, no I/O.

    Control points sit at 30%/70% along the leg with perpendicular
    jitter (<=12% of the leg length).
    """
    dx, dy = p3[0] - p0[0], p3[1] - p0[1]
    dist = math.hypot(dx, dy)
    if dist < 1:
        return [((p3), 0.0)]
    nx, ny = -dy / dist, dx / dist  # unit normal vector
    j1 = rng.uniform(-0.12, 0.12) * dist
    j2 = rng.uniform(-0.12, 0.12) * dist
    p1 = (p0[0] + dx * 0.3 + nx * j1, p0[1] + dy * 0.3 + ny * j1)
    p2 = (p0[0] + dx * 0.7 + nx * j2, p0[1] + dy * 0.7 + ny * j2)
    pts = []
    prev_t = 0.0
    for i in range(1, steps + 1):
        t = smoothstep(i / steps)
        pts.append((bezier(p0, p1, p2, p3, t),
                    max(0.004, (t - prev_t) * total_seg)))
        prev_t = t
    return pts


def _waypoints(x0, y0, x1, y1, rng, zigzag):
    """Intermediate waypoints for longer moves (spline-like path).

    Returns a list of (x, y) points between start and end, each offset
    perpendicular to the main direction — like the multi-node paths in
    human_mouse, but bounded (<= min(15% of distance, 100 px)) so the
    cursor never wanders far off course. Short moves get none.
    """
    dx, dy = x1 - x0, y1 - y0
    dist = math.hypot(dx, dy)
    if dist < 400 and not zigzag:
        return []
    n_mid = 2 if (zigzag and dist > 1200) else 1
    if dist > 400 and not zigzag and rng.random() >= 0.5:
        return []
    nx, ny = -dy / dist, dx / dist
    cap = min(0.15 * dist, 100.0)
    pts = []
    for k in range(1, n_mid + 1):
        f = k / (n_mid + 1) + rng.uniform(-0.06, 0.06)
        off = rng.uniform(-cap, cap)
        pts.append((x0 + dx * f + nx * off, y0 + dy * f + ny * off))
    return pts


def plan_move(x0, y0, x1, y1, rng, speed=1.0, zigzag=False, target_w=48):
    """Movement plan: list of ((x, y), sleep_s). Pure math, no I/O."""
    dx, dy = x1 - x0, y1 - y0
    dist = math.hypot(dx, dy)
    if dist < 3:
        return [((x1, y1), 0.0)]
    anchors = [(x0, y0)] + _waypoints(x0, y0, x1, y1, rng, zigzag) + [(x1, y1)]
    total = max(0.15, fitts_time(dist, target_w) * speed
                + rng.uniform(-0.03, 0.05))
    # Time per leg, proportional to leg length; steps likewise.
    leg_lens = [math.hypot(b[0] - a[0], b[1] - a[1])
                for a, b in zip(anchors, anchors[1:])]
    leg_sum = sum(leg_lens) or 1.0
    pts = []
    for (a, b), leg_len in zip(zip(anchors, anchors[1:]), leg_lens):
        steps = max(6, min(30, round(leg_len / 18)))
        pts.extend(_bezier_segment(a, b, rng, total * leg_len / leg_sum,
                                    steps))
    pts[-1] = ((x1, y1), pts[-1][1])
    # Overshoot: ~30% (more often on long moves) — pass the target by
    # 4-10 px along the approach direction, then correct back in 2-4
    # small steps.
    if rng.random() < (0.45 if dist > 150 else 0.30):
        over = rng.uniform(4, 10)
        ox, oy = x1 + dx / dist * over, y1 + dy / dist * over
        pts.append(((ox, oy), rng.uniform(0.02, 0.05)))
        for k in range(rng.randint(2, 4)):
            f = (k + 1) / 4.0
            pts.append(((ox + (x1 - ox) * f, oy + (y1 - oy) * f),
                        rng.uniform(0.015, 0.035)))
        pts.append(((x1, y1), 0.0))
    return pts


def do_move(x, y, click=False, button=1, hover_ms=140, overshoot=True,
            dry=False, rng=None, speed=1.0, zigzag=False, target_w=48,
            double=False):
    rng = rng or random.Random()
    x, y = clamp_point(x, y)
    x0, y0 = get_mouse()
    plan = plan_move(x0, y0, x, y, rng, speed=speed, zigzag=zigzag,
                     target_w=target_w)
    if not overshoot:  # drop the overshoot segment (everything after target)
        cut = next((i for i, (p, _) in enumerate(plan)
                    if round(p[0]) == x and round(p[1]) == y), len(plan) - 1)
        plan = plan[:cut + 1]
    if dry:
        print(f"[dry-run] move ({x0},{y0}) -> ({x},{y}): "
              f"{len(plan)} steps, total "
              f"{sum(s for _, s in plan):.2f}s, hover {hover_ms}ms"
              + (", +click" if click else "")
              + (", double" if double else "")
              + (f", speed x{speed}" if speed != 1.0 else "")
              + (", zigzag" if zigzag else ""))
        for (px, py), s in plan[:6]:
            print(f"  ({px:.0f},{py:.0f}) +{s * 1000:.0f}ms")
        if len(plan) > 6:
            print(f"  ... {len(plan) - 6} more steps")
        return
    for (px, py), s in plan:
        run_xdotool(["mousemove", str(int(round(px))), str(int(round(py)))])
        time.sleep(s)
    time.sleep(hover_ms / 1000.0)
    if click:
        run_xdotool(["click", str(button)])
        if double:
            time.sleep(rng.uniform(0.09, 0.26))
            run_xdotool(["click", str(button)])
    print(f"move -> ({x},{y}) {len(plan)} steps"
          + (" +click" if click else "")
          + (" x2" if double and click else ""))


def do_wander(dry=False, rng=None, speed=1.0, zigzag=False, target_w=48):
    """Move to a random point on screen (human_mouse's move_random).

    No click. Keeps a session looking alive while the agent thinks.
    """
    rng = rng or random.Random()
    w, h = screen_size()
    margin = 40
    x = rng.randint(margin, max(margin + 1, w - margin))
    y = rng.randint(margin, max(margin + 1, h - margin))
    do_move(x, y, dry=dry, rng=rng, speed=speed, zigzag=zigzag,
            target_w=target_w)


def do_scroll(direction, n, dry=False, rng=None):
    rng = rng or random.Random()
    button = BUTTON_UP if direction == "up" else BUTTON_DOWN
    left = n
    bursts = []
    while left > 0:
        b = min(left, rng.randint(2, 5))
        bursts.append(b)
        left -= b
    if dry:
        print(f"[dry-run] scroll {direction} {n} clicks in {len(bursts)} bursts: {bursts}")
        return
    for b in bursts:
        gap = rng.uniform(0.045, 0.06)  # burst start: gaps begin ~60ms
        for _ in range(b):
            run_xdotool(["click", button])
            time.sleep(max(0.02, gap * rng.uniform(0.7, 1.3)))
            gap *= 0.85  # inertia: faster inside a burst
        time.sleep(rng.uniform(0.09, 0.22))
    print(f"scroll {direction} {n} clicks ({len(bursts)} bursts)")


def plan_type(text, mean_ms=75, sd_ms=22, rng=None, typo_rate=0.0):
    """Typing plan: list of (char, sleep_before_s). Pure math.

    Extra pauses after punctuation attach to the NEXT character (the
    pause happens AFTER the punctuation is typed, before continuing).
    With typo_rate > 0, a letter is occasionally mistyped: the plan
    then contains the wrong letter, a backspace ('\\b'), and the right
    letter — visible in --dry-run, off by default.
    """
    rng = rng or random.Random()
    plan = []
    for i, ch in enumerate(text):
        d = rng.gauss(mean_ms / 1000.0, sd_ms / 1000.0)
        d = max(0.015, min(0.25, d))
        if i > 0 and text[i - 1] in PUNCT:
            d += max(0.05, rng.gauss(0.15, 0.05))
        elif rng.random() < 0.04:  # occasional "thinking" pause
            d += max(0.15, rng.gauss(0.4, 0.15))
        if (typo_rate > 0 and ch.isalpha() and i > 0
                and rng.random() < typo_rate):
            pool = (string.ascii_lowercase if ch.islower()
                    else string.ascii_uppercase)
            wrong = rng.choice([c for c in pool if c != ch])
            plan.append((wrong, d))
            plan.append(("\b", rng.uniform(0.08, 0.20)))
            plan.append((ch, max(0.015, rng.gauss(mean_ms / 1000.0,
                                                  sd_ms / 1000.0))))
        else:
            plan.append((ch, d))
    return plan


def do_type(text, mean_ms=75, sd_ms=22, dry=False, rng=None, typo_rate=0.0):
    rng = rng or random.Random()
    plan = plan_type(text, mean_ms, sd_ms, rng, typo_rate=typo_rate)
    if dry:
        total = sum(d for _, d in plan)
        print(f"[dry-run] type {len(plan)} events, total ~{total:.1f}s "
              f"(avg {total / max(1, len(plan)) * 1000:.0f}ms/char)")
        for ch, d in plan[:12]:
            shown = "<BS>" if ch == "\b" else repr(ch)
            print(f"  {shown} +{d * 1000:.0f}ms")
        if len(plan) > 12:
            print(f"  ... {len(plan) - 12} more chars")
        return
    for ch, d in plan:
        time.sleep(d)
        if ch == "\n":
            run_xdotool(["key", "Return"])
        elif ch == "\b":
            run_xdotool(["key", "BackSpace"])
        else:
            run_xdotool(["type", "--delay", "0", "--", ch])
    print(f"type {len(text)} chars (~{sum(d for _, d in plan):.1f}s)")


# ------------------------------------------------------------ key (v1.2.0)
# Keyboard navigation: the last rung of the browser fallback ladder
# (ambient MCP -> scroll -> vision -> human-input click -> keyboard ->
# report). Only allowlisted key specs reach xdotool — anything else is
# refused up front, so a model cannot smuggle an arbitrary xdotool
# argument through (fail closed, like the mouse lock).
_KEY_MODS = {"ctrl", "control", "alt", "shift", "super", "meta"}
_KEY_NAMES = {
    "Tab", "Return", "Escape", "space", "BackSpace", "Delete",
    "Up", "Down", "Left", "Right", "Page_Up", "Page_Down",
    "Home", "End", "Insert", "Caps_Lock", "Num_Lock",
    "Scroll_Lock", "Print", "Pause", "Menu",
} | {f"F{i}" for i in range(1, 13)}
# xdotool key names for punctuation (a bare char is not a key name).
_KEY_PUNCT = {
    "minus", "equal", "bracketleft", "bracketright", "semicolon",
    "apostrophe", "comma", "period", "slash", "backslash", "grave",
    "exclam", "at", "numbersign", "dollar", "percent", "asciicircum",
    "ampersand", "asterisk", "parenleft", "parenright",
    "underscore", "plus",
}


def validate_key_spec(spec):
    """Check one xdotool key spec (e.g. 'Tab', 'ctrl+l', 'Page_Down').

    Returns the spec unchanged when valid; raises ValueError otherwise.
    Pure — unit-testable without a display.
    """
    if not spec or not isinstance(spec, str):
        raise ValueError(f"empty key spec: {spec!r}")
    parts = spec.split("+")
    if any(not p for p in parts):
        raise ValueError(f"bad key spec {spec!r}: empty part")
    *mods, key = parts
    for m in mods:
        if m.lower() not in _KEY_MODS:
            raise ValueError(
                f"unknown modifier {m!r} in {spec!r} — allowed: "
                "ctrl, alt, shift, super, meta")
    if key in _KEY_NAMES or key in _KEY_PUNCT:
        return spec
    if len(key) == 1 and key.isalnum():
        return spec
    raise ValueError(
        f"unknown key {key!r} in {spec!r} — allowed: Tab, Return, "
        "Escape, space, BackSpace, Delete, arrows, Page_Up/Page_Down, "
        "Home/End, Insert, F1-F12, single letters/digits, ctrl/alt/"
        "shift/super+key")


def plan_key(keys, gap_ms=120, rng=None):
    """Key-press plan: list of (key_spec, sleep_before_s). Pure math.

    First key immediately, later keys after a human gap around gap_ms
    (0.7x-1.3x jitter). Raises ValueError on an invalid spec.
    """
    rng = rng or random.Random()
    plan = []
    for i, spec in enumerate(keys):
        validate_key_spec(spec)
        d = 0.0 if i == 0 else gap_ms / 1000.0 * rng.uniform(0.7, 1.3)
        plan.append((spec, d))
    return plan


def do_key(keys, gap_ms=120, dry=False, rng=None):
    rng = rng or random.Random()
    plan = plan_key(keys, gap_ms=gap_ms, rng=rng)
    if dry:
        print(f"[dry-run] key {' '.join(keys)}: {len(plan)} presses, "
              f"total ~{sum(d for _, d in plan):.2f}s")
        for k, d in plan:
            print(f"  {k} +{d * 1000:.0f}ms")
        return
    for spec, d in plan:
        time.sleep(d)
        run_xdotool(["key", spec])
    print(f"key {' '.join(keys)} ({len(plan)} presses)")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--version", action="version",
                   version=f"%(prog)s {__version__}")
    p.add_argument("--dry-run", action="store_true",
                   help="compute + print the plan, move nothing")
    # --dry-run also works AFTER the subcommand (e.g. `move 1 2 --dry-run`).
    # SUPPRESS default so the subparser never clobbers a --dry-run given
    # before the subcommand (argparse subparser defaults would do that).
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dry-run", action="store_true",
                        default=argparse.SUPPRESS,
                        help="compute + print the plan, move nothing")
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("move", help="move the mouse to (X, Y)",
                       parents=[common])
    m.add_argument("x", type=int)
    m.add_argument("y", type=int)
    m.add_argument("--click", action="store_true")
    m.add_argument("--button", type=int, default=1)
    m.add_argument("--hover-ms", type=int, default=140)
    m.add_argument("--no-overshoot", action="store_true")
    m.add_argument("--speed", type=float, default=1.0,
                   help="time scale: 0.5 faster, 2.0 slower (default 1.0)")
    m.add_argument("--zigzag", action="store_true",
                   help="force a zigzag path via waypoints")
    m.add_argument("--double", action="store_true",
                   help="click twice, human gap 90-260 ms")
    m.add_argument("--target-w", type=int, default=48,
                   help="target width in px for Fitts timing (default 48)")
    w = sub.add_parser("wander", help="move to a random point, no click",
                       parents=[common])
    w.add_argument("--speed", type=float, default=1.0)
    w.add_argument("--zigzag", action="store_true")
    w.add_argument("--target-w", type=int, default=48)
    s = sub.add_parser("scroll", help="scroll the wheel up/down",
                       parents=[common])
    s.add_argument("direction", choices=["up", "down"])
    s.add_argument("n", type=int, nargs="?", default=3)
    t = sub.add_parser("type", help="type text with human-like gaps",
                       parents=[common])
    t.add_argument("text", nargs="+")
    t.add_argument("--mean-ms", type=int, default=75)
    t.add_argument("--sd-ms", type=int, default=22)
    t.add_argument("--typo-rate", type=float, default=0.0,
                   help="e.g. 0.02: mistype 2%% of letters, BackSpace, fix")
    k = sub.add_parser("key", help="press keys (keyboard navigation)",
                       parents=[common])
    k.add_argument("keys", nargs="+",
                   help="e.g. Tab Return Escape ctrl+l Page_Down")
    k.add_argument("--gap-ms", type=int, default=120,
                   help="base gap between keys in ms (default 120)")
    sub.add_parser("where", help="print the current mouse position")
    a = p.parse_args(argv)
    if a.cmd == "where":
        print(" ".join(map(str, get_mouse())))
        return 0
    lock_fd = None if a.dry_run else acquire_lock()
    try:
        if a.cmd == "move":
            do_move(a.x, a.y, click=a.click, button=a.button,
                    hover_ms=a.hover_ms, overshoot=not a.no_overshoot,
                    dry=a.dry_run, speed=a.speed, zigzag=a.zigzag,
                    target_w=a.target_w, double=a.double)
        elif a.cmd == "wander":
            do_wander(dry=a.dry_run, speed=a.speed, zigzag=a.zigzag,
                      target_w=a.target_w)
        elif a.cmd == "scroll":
            do_scroll(a.direction, a.n, dry=a.dry_run)
        elif a.cmd == "type":
            do_type(" ".join(a.text), mean_ms=a.mean_ms, sd_ms=a.sd_ms,
                    dry=a.dry_run, typo_rate=a.typo_rate)
        elif a.cmd == "key":
            try:
                do_key(a.keys, gap_ms=a.gap_ms, dry=a.dry_run)
            except ValueError as e:
                sys.exit(f"error: {e}")
    finally:
        if lock_fd is not None:
            release_lock(lock_fd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
