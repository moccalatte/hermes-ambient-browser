#!/usr/bin/env python3
"""D44 browser lock — one lock dir, every browser driver.

One Chrome window, one browser-driving session at a time. Every driver
acquires the same file lock before its first browser-driving call and
releases it when its turn ends:

* CLI builders (-z sessions): acquire/release around the turn, by hand
  (see d44/coord/browser-lock-protocol.md).
* MCP servers (ambient-browser-mcp.py): acquire inside _handle on the
  first driving tools/call, release on browser_done / server exit /
  idle timeout — see mcp-lock-integration.md. This is what binds the
  goal-continuation worker and the scheduler: they drive through MCP
  like everyone else, so an MCP-side lock binds them with no core,
  config, or hook change.
* Hooks (B2): may use the same helpers to acquire for a session.

Lock dir (potion): /home/morph/workspace/d44-browser-lock
  holder.txt format: "<owner> pid=<pid> <UTC ISO8601> <note>"
  e.g. "mcp pid=3534094 2026-12-03T07:31:20Z goal-runner"
  e.g. "b3 pid=3533267 2026-12-03T07:31:20Z shopee-s0"
  The "pid=" token is new in D44; D43 holders ("b3 <slot> <ts>")
  have no pid and fall back to the age-only stale rule.

Acquire is an atomic mkdir. Release is `rm -rf` of the dir (NOT rmdir —
holder.txt lives inside; rmdir fails, D43 lesson). Release succeeds
only when the holder line belongs to the caller.

Stale rule (D43, kept): a lock is stale when its holder process is
dead AND the lock is older than the dead-grace (300 s), OR when the
holder has no pid and the lock is older than 120 min.

Idle rule (Phase 3, 2026-12-12; tightened 2026-12-15): an MCP holder
heartbeats holder.txt (mtime = last driving call, see touch(); the MCP
server also touches during a long call, so an actively-driving holder's
heartbeat never ages). A live MCP holder whose heartbeat is older than
idle_stale_s (default 180 s) is idle, not driving, and may be taken
over — before this, a live-but-idle gateway MCP held the lock forever
(12.9 h, Phase 0), and at the old 1800 s default a leftover server that
had made one call still blocked every new session for half an hour
(2026-12-15: a fresh session burned 2x120 s on 'browser busy').
Non-MCP holders (CLI builders holding by hand) keep the never-yank
rule: they have no heartbeat, so age proves nothing about their turn.
Every takeover is logged by the caller.

Fail-closed: if the lock dir cannot be read/written at all (FS error),
acquire() returns ok=False with reason "lock_unavailable" and the
caller must REFUSE the browser call, not drive un-locked. A broken
lock must block browsing, never silently permit a collision.

Stdlib only. No imports from the MCP server (it must stay importable
by hooks, tests, and the MCP server alike).
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone

DEFAULT_LOCK_DIR = "/home/morph/workspace/d44-browser-lock"
STALE_AGE_S = 7200          # 120 min (D43 protocol)
DEAD_GRACE_S = 300          # 5 min grace after holder death
IDLE_STALE_S = 180          # MCP heartbeat older than this = idle
PID_RE = re.compile(r"\bpid=(\d+)\b")


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(ts: str):
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:
        return None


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


def _read_holder(lock_dir: str) -> str | None:
    try:
        with open(os.path.join(lock_dir, "holder.txt"), encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return None


def _holder_age_s(lock_dir: str) -> float | None:
    try:
        return time.time() - os.path.getmtime(os.path.join(lock_dir, "holder.txt"))
    except Exception:
        return None


def holder_pid(holder: str | None) -> int | None:
    """Pid from a holder line, or None (D43 format has no pid)."""
    if not holder:
        return None
    m = PID_RE.search(holder)
    return int(m.group(1)) if m else None


TS_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\b")


def describe_holder(holder: str | None, age_s: float | None = None) -> str:
    """Human rendering of a holder line for busy messages.

    The raw line carries a UTC timestamp; agents reading it in a
    UTC+7 session misreported 05:03Z as '05:03 WIB' (2026-12-15).
    Render the claim time in local time with its zone name, plus
    heartbeat age when known, so nobody has to convert by eye.
    Never raises; falls back to the raw line."""
    if not holder:
        return "unknown holder"
    out = holder
    m = TS_RE.search(holder)
    if m:
        dt = _parse_utc(m.group(1))
        if dt is not None:
            local = dt.astimezone()  # system local zone
            out = (f"{holder} (claimed {local.strftime('%H:%M:%S %Z')}"
                   f" local time)")
    if age_s is not None:
        out += f", last activity {max(0, int(age_s))}s ago"
    return out


def is_stale(lock_dir: str, holder: str | None = None,
             stale_age_s: int = STALE_AGE_S,
             dead_grace_s: int = DEAD_GRACE_S,
             idle_stale_s: int = IDLE_STALE_S) -> bool:
    """Stale iff dead (with grace), pid-less and old, or an MCP
    holder whose heartbeat (holder.txt mtime) is idle-stale.

    Unreadable holder/age => not stale (fail-closed: the waiter
    keeps waiting / refuses, never yanks). A live non-MCP holder is
    never stale; a live MCP holder with a fresh heartbeat (actively
    driving) is never stale either.
    """
    holder = holder if holder is not None else _read_holder(lock_dir)
    age = _holder_age_s(lock_dir)
    if holder is None or age is None:
        return False
    pid = holder_pid(holder)
    if pid is not None:
        if not _pid_alive(pid):
            return age > dead_grace_s
        owner = holder.split(None, 1)[0] if holder.split() else ""
        return owner == "mcp" and age > idle_stale_s
    return age > stale_age_s


def status(lock_dir: str = DEFAULT_LOCK_DIR,
           idle_stale_s: int = IDLE_STALE_S) -> dict:
    """Current lock state (never raises)."""
    if not os.path.isdir(lock_dir):
        return {"held": False, "holder": None, "age_s": None,
                "pid": None, "stale": False}
    holder = _read_holder(lock_dir)
    age = _holder_age_s(lock_dir)
    return {"held": True, "holder": holder, "age_s": age,
            "pid": holder_pid(holder),
            "holder_desc": describe_holder(holder, age),
            "stale": is_stale(lock_dir, holder,
                              idle_stale_s=idle_stale_s)}


def _try_takeover(lock_dir: str, owner_line: str) -> bool:
    """Remove a stale lock dir and re-acquire it. Returns success."""
    try:
        shutil.rmtree(lock_dir, ignore_errors=True)
        os.mkdir(lock_dir)
        with open(os.path.join(lock_dir, "holder.txt"), "w", encoding="utf-8") as f:
            f.write(owner_line + "\n")
        return True
    except FileExistsError:
        return False
    except Exception:
        return False


def acquire(owner: str, note: str = "", lock_dir: str = DEFAULT_LOCK_DIR,
            wait_s: float = 0, poll_s: float = 5.0,
            idle_stale_s: int = IDLE_STALE_S) -> tuple[bool, dict]:
    """Acquire the D44 lock for `owner` (e.g. "mcp", "b3").

    owner_line written: "<owner> pid=<mypid> <UTC> <note>".
    wait_s>0: poll until the lock frees or wait_s elapses, then refuse.
    Returns (ok, info): info has holder/age_s/stale/reason; on a stale
    takeover info["takeover"]=True and the old holder line.
    Never raises.
    """
    owner_line = f"{owner} pid={os.getpid()} {_utcnow()} {note}".strip()
    deadline = time.time() + max(0.0, wait_s)
    while True:
        try:
            os.mkdir(lock_dir)
            with open(os.path.join(lock_dir, "holder.txt"), "w", encoding="utf-8") as f:
                f.write(owner_line + "\n")
            return True, {"holder": owner_line, "age_s": 0.0,
                          "stale": False, "takeover": False}
        except FileExistsError:
            pass
        except Exception as e:
            return False, {"reason": "lock_unavailable", "error": str(e)[:200],
                           "holder": None, "age_s": None, "stale": False}
        st = status(lock_dir, idle_stale_s=idle_stale_s)
        if st.get("stale"):
            old = st.get("holder")
            if _try_takeover(lock_dir, owner_line):
                return True, {"holder": owner_line, "age_s": 0.0,
                              "stale": True, "takeover": True,
                              "old_holder": old}
        if time.time() >= deadline:
            st["reason"] = "busy"
            return False, st
        time.sleep(min(poll_s, max(0.1, deadline - time.time())))


def touch(owner: str, lock_dir: str = DEFAULT_LOCK_DIR,
          expect_pid: int | None = None) -> bool:
    """Heartbeat: refresh holder.txt mtime when it is ours.

    Only the holding process may touch — owner token must match and,
    when expect_pid is given, the holder pid must be that pid (all
    MCP servers share the owner token "mcp"). Never raises.
    """
    try:
        holder = _read_holder(lock_dir)
        if not holder:
            return False
        first = holder.split(None, 1)[0] if holder.split() else ""
        if first != owner:
            return False
        if expect_pid is not None and holder_pid(holder) != expect_pid:
            return False
        os.utime(os.path.join(lock_dir, "holder.txt"), None)
        return True
    except Exception:
        return False


def release(owner: str, lock_dir: str = DEFAULT_LOCK_DIR,
            expect_pid: int | None = None) -> tuple[bool, dict]:
    """Release only when the holder line belongs to `owner`.

    Matches on the first token of holder.txt (the owner string) — the
    same check as the D43 protocol ("grep -q '^<builder-id> '").
    When expect_pid is given the holder pid must also match, so a
    stale MCP process can never release a newer holder's lock (all
    MCP servers share the owner token "mcp"). Release is `rm -rf`
    of the dir. Returns (ok, info). Never raises.
    """
    try:
        holder = _read_holder(lock_dir)
        if holder is None:
            if not os.path.isdir(lock_dir):
                return False, {"reason": "not_held"}
            return False, {"reason": "holder_unreadable", "holder": None}
        first = holder.split(None, 1)[0] if holder.split() else ""
        if first != owner:
            return False, {"reason": "not_mine", "holder": holder}
        if expect_pid is not None and holder_pid(holder) != expect_pid:
            return False, {"reason": "not_mine_pid", "holder": holder}
        shutil.rmtree(lock_dir, ignore_errors=True)
        return True, {"holder": holder}
    except Exception as e:
        return False, {"reason": "release_failed", "error": str(e)[:200]}


if __name__ == "__main__":
    # CLI for builders / shell hooks / protocol one-liners:
    #   d44_browser_lock.py acquire <owner> [note] [wait_s]
    #   d44_browser_lock.py release <owner>
    #   d44_browser_lock.py status
    import json as _json

    _lock_dir = os.environ.get("D44_LOCK_DIR", DEFAULT_LOCK_DIR)
    _argv = sys.argv[1:]
    if not _argv or _argv[0] not in ("acquire", "release", "status"):
        print("usage: d44_browser_lock.py acquire <owner> [note] [wait_s] | "
              "release <owner> | status")
        raise SystemExit(2)
    if _argv[0] == "acquire":
        _ok, _info = acquire(_argv[1], note=_argv[2] if len(_argv) > 2 else "",
                             lock_dir=_lock_dir,
                             wait_s=float(_argv[3]) if len(_argv) > 3 else 0)
        print("ACQUIRED" if _ok else "BUSY", _json.dumps(_info, ensure_ascii=False))
        raise SystemExit(0 if _ok else 1)
    if _argv[0] == "release":
        _ok, _info = release(_argv[1], lock_dir=_lock_dir)
        print("RELEASED" if _ok else "NOT-MINE", _json.dumps(_info, ensure_ascii=False))
        raise SystemExit(0 if _ok else 1)
    print(_json.dumps(status(_lock_dir), ensure_ascii=False))
