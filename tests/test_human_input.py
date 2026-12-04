#!/usr/bin/env python3
"""Pure-function tests for human_input.py — no xdotool, no display.

Run:  python3 tests/test_human_input.py
Exits 0 when all checks pass, 1 on the first failure.
"""
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import human_input as h

CHECKS = []


def check(name, cond):
    CHECKS.append((name, bool(cond)))
    if not cond:
        print(f"FAIL: {name}")
        sys.exit(1)
    print(f"ok: {name}")


def total(plan):
    return sum(s for _, s in plan)


# --- fitts_time ---------------------------------------------------------
check("fitts grows with distance",
      h.fitts_time(100, 48) < h.fitts_time(800, 48) < h.fitts_time(1500, 48))
check("fitts 800px/48px ~= 0.83s",
      abs(h.fitts_time(800, 48) - 0.825) < 0.02)
check("fitts smaller target takes longer",
      h.fitts_time(800, 20) > h.fitts_time(800, 100))

# --- plan_move endpoints --------------------------------------------------
for seed in (1, 2, 3, 42):
    plan = h.plan_move(100, 100, 800, 400, random.Random(seed))
    check(f"plan_move ends exactly on target (seed {seed})",
          plan[-1][0] == (800, 400))
    check(f"plan_move sleeps are non-negative (seed {seed})",
          all(s >= 0 for _, s in plan))
    check(f"plan_move step count sane (seed {seed})",
          12 <= len(plan) <= 70)

plan = h.plan_move(100, 100, 101, 101, random.Random(1))
check("plan_move tiny move returns single point", plan == [((101, 101), 0.0)])

# --- speed scaling ---------------------------------------------------------
t_slow = total(h.plan_move(0, 0, 900, 300, random.Random(5), speed=2.0))
t_norm = total(h.plan_move(0, 0, 900, 300, random.Random(5), speed=1.0))
t_fast = total(h.plan_move(0, 0, 900, 300, random.Random(5), speed=0.5))
check("speed 2.0 slower than 1.0 slower than 0.5", t_slow > t_norm > t_fast)

# --- waypoints ---------------------------------------------------------------
check("short move has no waypoints",
      h._waypoints(0, 0, 100, 50, random.Random(1), zigzag=False) == [])
wps = h._waypoints(0, 0, 800, 0, random.Random(2), zigzag=True)
check("zigzag long move has waypoints", len(wps) >= 1)
for wx, wy in wps:
    # Distance from the waypoint to the straight start->end line.
    check("waypoint offset bounded (<=100px)",
          abs(wy) <= 100.0 + 1e-9)

# --- determinism ---------------------------------------------------------------
p1 = h.plan_move(0, 0, 500, 300, random.Random(99))
p2 = h.plan_move(0, 0, 500, 300, random.Random(99))
check("same seed gives same plan", p1 == p2)

# --- plan_type ---------------------------------------------------------------
plan = h.plan_type("hello", rng=random.Random(3))
check("plan_type no-typo keeps every char",
      [c for c, _ in plan] == list("hello"))
check("plan_type gaps are bounded",
      all(0.015 <= d <= 0.65 for _, d in plan))

plan = h.plan_type("hello world", rng=random.Random(4), typo_rate=1.0)
check("typo_rate=1.0 inserts backspaces",
      any(c == "\b" for c, _ in plan))
# Replay the plan the way a screen would: backspace removes the last char.
screen = []
for c, _ in plan:
    if c == "\b":
        screen.pop()
    else:
        screen.append(c)
check("typo plan still types the original text",
      "".join(screen) == "hello world")

# --- key (v1.2.0) -----------------------------------------------------------
check("validate_key_spec accepts plain keys",
      all(h.validate_key_spec(k) == k
          for k in ("Tab", "Return", "Escape", "space", "Up", "Down",
                    "Page_Down", "Home", "End", "F12", "a", "9")))
check("validate_key_spec accepts combos",
      h.validate_key_spec("ctrl+l") == "ctrl+l"
      and h.validate_key_spec("control+Tab") == "control+Tab"
      and h.validate_key_spec("shift+Tab") == "shift+Tab"
      and h.validate_key_spec("super+space") == "super+space")
for bad in ("", "cmd+Tab", "foo", "ctrl+", "+Tab", "ctrl+foo",
            "alt+F13", "hyper+Tab", "Tab+Return", "enter"):
    try:
        h.validate_key_spec(bad)
        check(f"validate_key_spec rejects {bad!r}", False)
    except ValueError:
        check(f"validate_key_spec rejects {bad!r}", True)

plan = h.plan_key(["Tab", "Tab", "Return"], rng=random.Random(7))
check("plan_key keeps every key in order",
      [k for k, _ in plan] == ["Tab", "Tab", "Return"])
check("plan_key first press is immediate, later gaps ~gap_ms",
      plan[0][1] == 0.0
      and all(0.07 <= d <= 0.17 for _, d in plan[1:]))
p1 = h.plan_key(["Tab", "Return"], rng=random.Random(11))
p2 = h.plan_key(["Tab", "Return"], rng=random.Random(11))
check("plan_key deterministic for same seed", p1 == p2)
try:
    h.plan_key(["Tab", "nope"], rng=random.Random(1))
    check("plan_key rejects a bad spec", False)
except ValueError:
    check("plan_key rejects a bad spec", True)

print(f"\n{len(CHECKS)} checks passed")
