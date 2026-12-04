#!/usr/bin/env python3
"""Check that the Hermes gateway actually registered the MCP tools this
server file serves (Ronde 5, R5-A2).

Background (proven live 2026-12-04): the gateway registers an MCP
server's tool list ONCE, at gateway start, and a stdio-server respawn
after a file deploy does NOT re-list/re-register tools. R4-6 deployed
``browser_cdp_click`` (MCP v1.4.1), killed the old server, smoke-tested
a freshly spawned server (tools/list: 23 tools, click landed) — and the
agent still could not call the tool in 3 vague runs, because the
gateway's registry still held the 22 tools from gateway start (00:27
WIB) and ``tool_search`` reads that same registry. The failure was
invisible: the deploy looked done (file + smoke PASS) while adoption
was 0/3.

This script makes that failure visible BEFORE any agent run. It
compares three independent sources of truth for one server:

  1. LIVE:     tools/list from a freshly spawned server process
               (the file as it exists now).
  2. CACHE:    ~/.hermes/profiles/mayo/cache/mcp_schema_cache.json
               (what the gateway wrote at last live registration).
  3. REGISTRY: the latest "registered N tool(s)" line for the server in
               the profile agent.log (what the gateway actually serves
               to agents right now).

Exit codes (fail-closed — an unreadable source is never reported OK):
  0  all three agree (same tool-name set)
  2  STALE: live has tools the cache and/or registry lack (or vice
     versa) — do NOT run agent browser work until the gateway has
     re-discovered the server (gateway restart / reconcile) and this
     check passes again.
  1  cannot verify (missing file, unparsable input, live probe failed)

Read-only w.r.t. the gateway: it never kills, restarts, or reconfigures
anything, and never opens a browser tab. The live probe spawns a
throwaway server process (stdio, like the smoke driver) and only calls
initialize + tools/list — no CDP, no Chrome needed.

Usage (on potion, from the ambient-browser repo):
  python3 scripts/mcp_registration_check.py
  python3 scripts/mcp_registration_check.py --no-live   # cache vs registry only
  python3 scripts/mcp_registration_check.py --json
  python3 scripts/mcp_registration_check.py --cache <path> --agent-log <path>

Stdlib only. Tests: tests/test_mcp_registration_check.py
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

DEFAULT_SERVER = "ambient_browser"

_REGISTERED_RE = re.compile(
    r"MCP server '(?P<server>[^']+)' \(stdio\): registered "
    r"(?P<n>\d+) tool\(s\): (?P<names>.*)$")


def live_tool_names(mcp_file: str | os.PathLike, timeout: float = 30.0,
                    ) -> list[str]:
    """tools/list from a freshly spawned server (initialize + tools/list).

    Raises RuntimeError on spawn failure, timeout, or malformed reply.
    """
    proc = subprocess.Popen(
        [sys.executable, str(mcp_file)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, bufsize=1)
    try:
        import select

        def _readline() -> str:
            assert proc.stdout is not None
            ready, _, _ = select.select([proc.stdout], [], [], timeout)
            if not ready:
                raise RuntimeError(
                    f"MCP server did not reply within {timeout}s")
            return proc.stdout.readline()

        def _send(payload: dict) -> None:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()

        def _rpc(payload: dict) -> dict:
            _send(payload)
            line = _readline()
            if not line:
                err = proc.stderr.read() if proc.stderr else ""
                raise RuntimeError(
                    f"MCP server exited without a reply: {err[:500]}")
            return json.loads(line)

        init = _rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                     "params": {"protocolVersion": "2024-11-05",
                                "capabilities": {},
                                "clientInfo": {"name": "mcp-registration-check",
                                               "version": "1.0"}}})
        if "error" in init:
            raise RuntimeError(f"initialize failed: {init['error']}")
        _send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        listed = _rpc({"jsonrpc": "2.0", "id": 2,
                       "method": "tools/list", "params": {}})
        if "error" in listed:
            raise RuntimeError(f"tools/list failed: {listed['error']}")
        tools = listed.get("result", {}).get("tools", [])
        return [t["name"] for t in tools if isinstance(t, dict) and "name" in t]
    finally:
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass


def cache_tool_names(cache_path: str | os.PathLike,
                     server: str = DEFAULT_SERVER) -> list[str]:
    """Tool names for `server` from mcp_schema_cache.json.

    Raises FileNotFoundError / ValueError on missing or malformed input.
    """
    data = json.loads(Path(cache_path).read_text(encoding="utf-8-sig"))
    entry = data.get(server)
    if not isinstance(entry, dict):
        raise ValueError(f"no '{server}' entry in {cache_path}")
    tools = entry.get("tools")
    if not isinstance(tools, list):
        raise ValueError(f"'{server}' entry in {cache_path} has no tools list")
    return [t["name"] for t in tools
            if isinstance(t, dict) and "name" in t]


def registered_tool_names(agent_log_path: str | os.PathLike,
                          server: str = DEFAULT_SERVER) -> list[str] | None:
    """Tool names from the LATEST 'registered N tool(s)' line in agent.log.

    Returns None when the log has no such line for the server (nothing
    registered yet in this log's lifetime — unverifiable, not "zero").
    """
    found: list[str] | None = None
    prefix = f"mcp__{server}__"
    with open(agent_log_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = _REGISTERED_RE.search(line)
            if m and m.group("server") == server:
                # agent.log lists registry names (mcp__<server>__<tool>);
                # live/cache use bare tool names — strip the prefix so
                # the three sources compare on the same names.
                found = [(n[len(prefix):] if n.startswith(prefix) else n)
                         for n in (x.strip() for x in
                                   m.group("names").split(","))
                         if n]
    return found


def compare(live: list[str], cache: list[str],
            registered: list[str] | None) -> dict:
    """Set-compare the three sources. `registered=None` means unknown."""
    live_s, cache_s = set(live), set(cache)
    reg_s = set(registered) if registered is not None else None
    missing_from_cache = sorted(live_s - cache_s)
    missing_from_registry = (sorted(live_s - reg_s)
                             if reg_s is not None else None)
    extra_in_cache = sorted(cache_s - live_s)
    extra_in_registry = (sorted(reg_s - live_s)
                         if reg_s is not None else None)
    stale = bool(missing_from_cache or extra_in_cache
                 or (missing_from_registry is not None
                     and (missing_from_registry or extra_in_registry)))
    return {
        "live_count": len(live_s),
        "cache_count": len(cache_s),
        "registered_count": (len(reg_s) if reg_s is not None else None),
        "missing_from_cache": missing_from_cache,
        "missing_from_registry": missing_from_registry,
        "extra_in_cache": extra_in_cache,
        "extra_in_registry": extra_in_registry,
        "stale": stale,
    }


def _default_paths() -> tuple[Path, Path, Path]:
    here = Path(__file__).resolve().parent.parent
    mcp_file = here / "ambient-browser-mcp.py"
    home = Path.home()
    cache = (home / ".hermes" / "profiles" / "mayo" / "cache"
             / "mcp_schema_cache.json")
    agent_log = (home / ".hermes" / "profiles" / "mayo" / "logs"
                 / "agent.log")
    return mcp_file, cache, agent_log


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Compare live MCP tools/list vs Hermes schema cache "
                    "vs gateway registry (agent.log).")
    mcp_default, cache_default, log_default = _default_paths()
    ap.add_argument("--mcp-file", default=str(mcp_default))
    ap.add_argument("--cache", default=str(cache_default))
    ap.add_argument("--agent-log", default=str(log_default))
    ap.add_argument("--server", default=DEFAULT_SERVER)
    ap.add_argument("--no-live", action="store_true",
                    help="skip the live probe; compare cache vs registry only")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    problems: list[str] = []
    live: list[str] | None = None
    if not args.no_live:
        try:
            live = live_tool_names(args.mcp_file)
        except Exception as exc:  # noqa: BLE001 - report, don't crash
            problems.append(f"live probe failed: {exc}")
    try:
        cache = cache_tool_names(args.cache, args.server)
    except Exception as exc:  # noqa: BLE001
        problems.append(f"cache unreadable: {exc}")
        cache = []
    try:
        registered = registered_tool_names(args.agent_log, args.server)
    except Exception as exc:  # noqa: BLE001
        problems.append(f"agent.log unreadable: {exc}")
        registered = None
    if registered is None and not problems:
        problems.append("agent.log has no 'registered N tool(s)' line for "
                        f"'{args.server}' — registry state unknown")

    if problems:
        result = {"ok": False, "problems": problems,
                  "live": live, "cache": cache, "registered": registered}
        print(json.dumps(result, indent=2) if args.json else
              "CANNOT VERIFY (exit 1):\n" + "\n".join(f"  - {p}" for p in problems))
        return 1

    if live is None:  # --no-live: cache vs registry only
        cache_s, reg_s = set(cache), set(registered or [])
        stale = cache_s != reg_s
        result = {"ok": not stale, "live": None, "cache_count": len(cache_s),
                  "registered_count": len(reg_s),
                  "missing_from_registry": sorted(cache_s - reg_s),
                  "extra_in_registry": sorted(reg_s - cache_s),
                  "stale": stale}
        if args.json:
            print(json.dumps(result, indent=2))
        elif stale:
            print("STALE (exit 2): cache and registry disagree:\n"
                  f"  missing_from_registry={result['missing_from_registry']}\n"
                  f"  extra_in_registry={result['extra_in_registry']}")
        else:
            print(f"OK: cache == registry ({len(cache_s)} tools, live probe skipped)")
        return 2 if stale else 0

    result = compare(live, cache, registered)
    result["ok"] = not result["stale"]
    if args.json:
        print(json.dumps(result, indent=2))
    elif result["stale"]:
        print("STALE (exit 2): live tools/list disagrees with cache/registry:\n"
              f"  live={result['live_count']} cache={result['cache_count']} "
              f"registered={result['registered_count']}\n"
              f"  missing_from_cache={result['missing_from_cache']}\n"
              f"  missing_from_registry={result['missing_from_registry']}\n"
              f"  extra_in_cache={result['extra_in_cache']}\n"
              f"  extra_in_registry={result['extra_in_registry']}\n"
              "  Do NOT run agent browser work: re-discover the server "
              "(gateway restart / reconcile), then re-run this check.")
    else:
        print(f"OK: live == cache == registry "
              f"({result['live_count']} tools, server '{args.server}')")
    return 2 if result["stale"] else 0


if __name__ == "__main__":
    sys.exit(main())
