#!/usr/bin/env python3
"""Unit tests for scripts/mcp_registration_check.py (Ronde 5, R5-A2).

Stdlib unittest only, no Chrome, no network, no gateway:
  - compare(): the exact Dec-4 case (live 23 tools incl.
    browser_cdp_click vs cache/registry 22) reports STALE and names the
    missing tool; full agreement reports ok; registry unknown is
    reported, not treated as zero tools.
  - cache_tool_names() / registered_tool_names(): parse fixtures
    (cache with 22 tools, agent.log with the 00:27 22-tool line plus a
    later 23-tool line — last line wins); missing cache raises.
  - live_tool_names(): spawn the real repo server file and read
    tools/list (initialize + tools/list only — no CDP, no Chrome).

Run: python3 tests/test_mcp_registration_check.py
(from ~/workspace/ambient-browser/)
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import mcp_registration_check as chk  # noqa: E402

BASE22 = [
    "browser_open", "browser_login_status", "browser_wait",
    "browser_scroll", "browser_scroll_to_end", "browser_click_post",
    "browser_read_replies", "browser_read", "browser_safe_collect",
    "browser_safe_mode", "browser_locate", "browser_screenshot",
    "browser_click", "browser_type", "browser_back", "browser_point",
    "browser_human_click", "browser_human_scroll", "browser_human_type",
    "browser_key", "browser_list_tabs", "browser_done",
]
LIVE23 = BASE22 + ["browser_cdp_click"]


def _cache_file(names):
    fd, path = tempfile.mkstemp(suffix=".json")
    with open(fd, "w", encoding="utf-8") as fh:
        json.dump({"ambient_browser": {
            "fingerprint": "test", "tools": [
                {"name": n, "description": "", "inputSchema": {}}
                for n in names],
            "utility_tools": [], "ttl_ms": 0,
            "written_at": 1796318841.84, "cache_scope": "private"}}, fh)
    return path


def _agent_log(lines):
    fd, path = tempfile.mkstemp(suffix=".log")
    with open(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return path


class CompareTest(unittest.TestCase):
    def test_dec4_case_live23_vs_cache22_registry22_is_stale(self):
        r = chk.compare(LIVE23, BASE22, BASE22)
        self.assertTrue(r["stale"])
        self.assertEqual(r["live_count"], 23)
        self.assertEqual(r["cache_count"], 22)
        self.assertEqual(r["registered_count"], 22)
        self.assertEqual(r["missing_from_cache"], ["browser_cdp_click"])
        self.assertEqual(r["missing_from_registry"], ["browser_cdp_click"])
        self.assertEqual(r["extra_in_cache"], [])
        self.assertEqual(r["extra_in_registry"], [])

    def test_all_agree_is_ok(self):
        r = chk.compare(LIVE23, LIVE23, LIVE23)
        self.assertFalse(r["stale"])
        self.assertEqual(r["missing_from_cache"], [])
        self.assertEqual(r["missing_from_registry"], [])

    def test_registry_unknown_is_not_zero(self):
        r = chk.compare(LIVE23, LIVE23, None)
        self.assertFalse(r["stale"])  # cache agrees; registry unknown
        self.assertIsNone(r["registered_count"])
        self.assertIsNone(r["missing_from_registry"])

    def test_extra_in_cache_is_stale(self):
        r = chk.compare(BASE22, LIVE23, BASE22)
        self.assertTrue(r["stale"])
        self.assertEqual(r["extra_in_cache"], ["browser_cdp_click"])


class ParseTest(unittest.TestCase):
    def test_cache_tool_names(self):
        p = _cache_file(BASE22)
        try:
            self.assertEqual(chk.cache_tool_names(p), BASE22)
        finally:
            Path(p).unlink()

    def test_cache_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            chk.cache_tool_names("/nonexistent/mcp_schema_cache.json")

    def test_cache_missing_server_raises(self):
        p = _cache_file(BASE22)
        try:
            with self.assertRaises(ValueError):
                chk.cache_tool_names(p, server="other_server")
        finally:
            Path(p).unlink()

    def test_registered_last_line_wins(self):
        line22 = ("2026-12-04 00:27:21,845 INFO tools.mcp_tool: MCP server "
                  "'ambient_browser' (stdio): registered 22 tool(s): "
                  + ", ".join("mcp__ambient_browser__" + n for n in BASE22))
        line23 = ("2026-12-04 15:00:00,000 INFO tools.mcp_tool: MCP server "
                  "'ambient_browser' (stdio): registered 23 tool(s): "
                  + ", ".join("mcp__ambient_browser__" + n for n in LIVE23))
        p = _agent_log(["noise line", line22, "more noise", line23])
        try:
            got = chk.registered_tool_names(p)
            self.assertEqual(len(got), 23)
            self.assertIn("browser_cdp_click", got)
            self.assertNotIn("mcp__ambient_browser__browser_cdp_click", got)
        finally:
            Path(p).unlink()

    def test_registered_none_when_no_line(self):
        p = _agent_log(["nothing here", "no registration at all"])
        try:
            self.assertIsNone(chk.registered_tool_names(p))
        finally:
            Path(p).unlink()


class LiveProbeTest(unittest.TestCase):
    def test_live_tools_list_has_cdp_click(self):
        mcp_file = (Path(__file__).resolve().parent.parent
                    / "ambient-browser-mcp.py")
        names = chk.live_tool_names(mcp_file, timeout=30.0)
        self.assertIn("browser_cdp_click", names)
        self.assertGreaterEqual(len(names), 23)
        for n in BASE22:
            self.assertIn(n, names)


class MainTest(unittest.TestCase):
    def test_main_stale_exit2_on_dec4_fixtures(self):
        cache = _cache_file(BASE22)
        log = _agent_log([
            "2026-12-04 00:27:21,845 INFO tools.mcp_tool: MCP server "
            "'ambient_browser' (stdio): registered 22 tool(s): "
            + ", ".join("mcp__ambient_browser__" + n for n in BASE22)])
        mcp_file = (Path(__file__).resolve().parent.parent
                    / "ambient-browser-mcp.py")
        try:
            rc = chk.main(["--mcp-file", str(mcp_file),
                           "--cache", cache, "--agent-log", log])
            self.assertEqual(rc, 2)
        finally:
            Path(cache).unlink()
            Path(log).unlink()

    def test_main_cannot_verify_exit1_on_missing_cache(self):
        mcp_file = (Path(__file__).resolve().parent.parent
                    / "ambient-browser-mcp.py")
        log = _agent_log(["x"])
        try:
            rc = chk.main(["--mcp-file", str(mcp_file),
                           "--cache", "/nonexistent/cache.json",
                           "--agent-log", log])
            self.assertEqual(rc, 1)
        finally:
            Path(log).unlink()


if __name__ == "__main__":
    unittest.main()
