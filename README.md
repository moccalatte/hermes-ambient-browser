# hermes-ambient-browser

Give your Hermes agent a browser it actually uses — your own Chrome,
already logged in, one profile, always the same one.

Ask it to check what's trending, open a post and read the replies, or ask
Gemini something, and it does it in your browser, with your logins — no
new accounts, no copied profiles, no instructions pasted into its prompt.
The browser stays yours: the agent works in one tab it manages, and it
never touches your own tabs.

> Unofficial community project. Not affiliated with or endorsed by Nous
> Research (Hermes Agent).

```
Hermes agent ──MCP (stdio)──> ambient-browser-mcp.py ──CDP──> your Chrome
                                                          (one profile,
                                                           signed in)
```

## What you get

- **Your real browser, not a throwaway one.** The agent uses the Chrome
  profile you already live in — your X, Threads, Facebook, Gemini and
  Google sessions, already logged in.
- **One profile, always.** The agent never switches profiles and never
  launches a second browser. Same profile every time, so logins and
  context carry over.
- **Tools that do the work, not prose the model must follow.** Twenty-one
  small MCP tools (`browser_open`, `browser_wait`, `browser_read` … plus
  `browser_scroll_to_end`, `browser_read_replies`, `browser_locate`,
  the safe-scrape pair `browser_safe_collect` / `browser_safe_mode`
  (v1.3.0, D41) and the human-input rung `browser_point`,
  `browser_screenshot`, `browser_human_click/scroll/type`,
  `browser_key`) with simple arguments. The waiting, scrolling, tab
  cleanup and reply extraction
  all happen in code, so even a weak model gets it right. When a site
  ignores injected clicks, the physical-input rung (OS-level mouse via
  `human_input.py`) passes the bot-entropy check instead — see
  `skills/mayo-browser/SKILL.md` in hermes-muse-like for the full
  fallback ladder.
- **An agent that actually picks the browser.** A small hook makes sure
  general browsing goes through these tools instead of the generic
  `browser_exec` — while a sanctioned workflow such as a scraper
  extension keeps working untouched.

## Quick start

### 1. Start your Chrome with remote debugging, once

```bash
chrome --remote-debugging-port=9222 --remote-debugging-address=127.0.0.1
```

Log in to the sites you need, then leave this Chrome running. That is
the whole browser setup — the agent will attach to this same Chrome
every time. (On Windows, add the flags to your Chrome shortcut's target
instead; on macOS the same flags work from a terminal.)

### 2. Copy the server

```bash
mkdir -p ~/.local/share/browser-tools
cp ambient-browser-mcp.py ~/.local/share/browser-tools/
chmod +x ~/.local/share/browser-tools/ambient-browser-mcp.py
```

On Windows, put it somewhere stable instead, e.g.
`C:\Users\<you>\browser-tools\ambient-browser-mcp.py`.

### 3. Tell each Hermes profile about it

In `~/.hermes/profiles/<profile>/config.yaml` (on Windows,
`%USERPROFILE%\.hermes\profiles\<profile>\config.yaml`), add:

```yaml
mcp_servers:
  ambient_browser:
    command: python3
    args: ["/home/<user>/.local/share/browser-tools/ambient-browser-mcp.py"]
```

On Windows use `command: python` (or `py -3`) and the Windows path to
the file. Repeat for every profile that should browse. The name
`ambient_browser` is yours to change, with one rule: it must not equal
the name of any plugin toolset (see "Why MCP, not a plugin?" below).

### 4. Add the enforcement hook (recommended)

```bash
cp browser-enforce.py ~/.hermes/agent-hooks/
chmod +x ~/.hermes/agent-hooks/browser-enforce.py
```

In each profile's `config.yaml`, under `hooks: pre_tool_call:`, add:

```yaml
    - matcher: "browser_exec"
      command: "/home/<user>/.hermes/agent-hooks/browser-enforce.py"
      timeout: 10
```

Then register consent in each profile's `shell-hooks-allowlist.json`
(and the global one at `~/.hermes/shell-hooks-allowlist.json`):

```json
{ "event": "pre_tool_call",
  "command": "/home/<user>/.hermes/agent-hooks/browser-enforce.py",
  "approved_at": "<current UTC time>",
  "script_mtime_at_approval": "<the script file's mtime>" }
```

If the hook is ever skipped at runtime, the allowlist entry is the
first thing to check. The hook is what turns "the tools exist" into
"the agent uses them" — see "How it works".

### 5. Restart the gateway and try it

```bash
hermes -p default gateway restart --all
```

In a fresh chat session, ask for something vague, with no method words
— for example: *"have a look at X and tell me what's trending today,
top 3, don't like / post / comment."* What you should see: the agent
opens your browser, waits for the feed, reads it, and reports back —
without ever calling `browser_exec`. If it does try `browser_exec`,
the hook blocks it and the agent switches to the browser tools on its
own. Blocks are logged to
`~/.local/share/browser-tools/hook-browser-enforce.log`; browser calls
to `~/.local/share/browser-tools/ambient-browser-mcp.log`.

## How it works

Three parts, each small enough to read in one sitting. Everything is
plain Python with no third-party packages — no Node, no npm.

**The MCP server (`ambient-browser-mcp.py`) — the tools.** It speaks
MCP over stdio (the standard way Hermes connects helper programs) and
drives your Chrome through CDP, the Chrome DevTools Protocol — the same
local control channel developer tools use. It exposes twenty-five tools
(listed below). Every call also tidies tabs: tabs the agent created get
closed, surplus blank tabs get closed, and your own tabs are never
touched.

**The enforcement hook (`browser-enforce.py`) — the steering.** Hermes
lets you run a small script before every tool call. This one looks at
`browser_exec` calls: if the call is allow-listed (by default, calls to
a scraper browser extension), it passes through; anything else is
blocked, and the block message tells the model exactly which browser
tools to use instead. `computer_use` is not touched — it stays
available as the desktop fallback.

**The plugin (`plugin/`) — included, but not the route.** It contains
the original eight tools as a Hermes plugin (the MCP server has since
grown to twenty-five: `browser_list_tabs`, `browser_done`,
`browser_scroll_to_end`, `browser_read_replies`, `browser_locate`,
`browser_screenshot`, `browser_point`, `browser_human_click`,
`browser_human_scroll`, `browser_human_type`, `browser_key`,
`browser_safe_collect`, `browser_safe_mode`). The plugin
is not kept in lock-step with the MCP server — it is here for hosts where
plugin toolsets load; read the next section before relying on it. To
install it: copy `plugin/` to `~/.hermes/plugins/ambient-browser/`,
add `ambient-browser` to the profile's `plugins.enabled` list, and
restart the gateway. (Its toolset is named `ambient_browser` — use
that name in `platform_toolsets` if you need the tools on a specific
platform.)

### Why MCP, not a plugin?

Hermes has two ways to give an agent new tools: plugins and MCP
servers. In chat sessions (Discord, Telegram, the web app), Hermes runs
agents inside a restricted worker that **strips all plugin toolsets by
design** — plugins are treated as user customizations, and the safe
worker never imports them. A plugin's browser tools therefore register
fine on the host but never reach the agent in chat.

MCP servers are different: the worker connects the profile's configured
MCP servers itself, and MCP toolsets are not plugin toolsets. So the
MCP server is the route that actually reaches the agent. That is the
whole reason this repo is built around it.

A second reason: for a vague task, the model often does not pick a
browsing tool at all — it reaches for `browser_exec` or `web_search`
out of habit, because tool search is keyword-based and habit wins over
the catalog. The hook exists to close that gap in code, not in prose.

## The tools

All eight work on **one managed tab** in your persistent Chrome. A
keep-list at `~/.config/browser-tools/keep-tabs.txt` spares matching
tabs from cleanup.

| Tool | What it does |
| --- | --- |
| `browser_open(url)` | Navigate the managed tab to a full `https` URL. Returns title + URL after load, plus `wall` when the page is a login/captcha wall instead of content. |
| `browser_wait(selector, timeout_s)` | Poll until the selector matches content (default `article`, up to 60 s). Returns count + `ready`. Feeds need this — reading instantly returns 0 articles. When nothing matches, reports `wall` so you know why. |
| `browser_scroll(times)` | Scroll the managed tab, report the article count. |
| `browser_scroll_to_end(max_scrolls, stall_rounds)` | Scroll until the feed is exhausted (`reached_end=true`) or the scroll budget runs out. Stops on its own when nothing new loads — use when you need ALL of a feed. |
| `browser_click_post(index)` | Open a feed post's detail page (navigates to the post URL, no synthetic click) with its replies. Knows X (`/status/`), Threads (`/post/`), YouTube (`/watch?`, `/shorts/`), Facebook (`/posts/`), Reddit (`/comments/`). |
| `browser_read_replies(max_replies, expand_rounds)` | Structured replies on a post detail page (author, text, time, url, `main` for the original post). Expands "show more replies", scrolls to load lazy replies, dedupes, reports `total_found` / `returned` / `truncated` / `more_remaining`. |
| `browser_read()` | Title + URL + body text of the managed tab, plus `wall` when the page is blocked. |
| `browser_locate(text, selector)` | Screen coordinates (x, y) of an element — the bridge to physical human-input clicks. Read-only; locates, never clicks. |
| `browser_screenshot()` | PNG screenshot of the managed tab, saved to a file (returns the path) — the vision step. |
| `browser_click(text)` | Click a button or link by visible text — or by `aria-label` / `title` for icon-only buttons (e.g. Gemini's send button). A disabled button is reported honestly instead of faked as success. |
| `browser_type(text, submit)` | Type into the first visible text field (or an explicit selector) so React-controlled fields pick it up. `submit=true` presses Enter. After submitting a chat prompt, the answer takes seconds — read again, don't conclude failure from the first read. |
| `browser_back()` | Go back one page in the managed tab. |
| `browser_list_tabs()` | Read-only list of open tabs (which one is managed). |
| `browser_done()` | End of use: close agent-created tabs, restore the managed tab to its pre-use URL (skipped if the user used the tab since). |
| `browser_point(selector)` | Screen coordinates (x, y) of an element (CDP read + window-offset correction). Never use raw `getBoundingClientRect` — it misses by ~560px left + ~185px up in a floating Chrome window. |
| `browser_human_click(selector, x, y)` | Physical mouse move (Bezier curve) + click via `human_input.py` (lock 120 s). Prefer `selector`; use `x, y` only from `browser_screenshot` + vision or `browser_point` in the same turn. |
| `browser_human_scroll(direction, n)` | Physical wheel scroll (burst + jitter). Use when CDP scroll does not move the page (bot-sensitive site). |
| `browser_human_type(text, submit)` | Physical typing (Gaussian delays). Click the field first with `browser_human_click`. |
| `browser_key(key)` | One keyboard key (`Tab`, `Escape`, `Page_Down`, `Enter`, `ctrl+l`, ...). Keyboard-navigation rung. |
| `browser_safe_collect(max_items, scroll_rounds)` | SAFE-SCRAPE collect (v1.3.0, D41): feed posts / replies ONLY from the live DOM already rendered in the managed tab — scroll-only, no clicks, no navigation while safe mode is on; every item stamped provenance `live-dom` + page URL + collected_at. A `url` argument or `force_expand=true` is refused while safe mode is on. |
| `browser_safe_mode(set)` | Report safe-scrape mode (on/off + source); `set='on'/'off'` flips it for the running process only (logged). |

## Safe-scrape mode (v1.3.0, D41)

Safe mode is ON by default (`BROWSER_SAFE_SCRAPE=1`). Content may only
come from the DOM already rendered in the managed tab:

- ALLOWED: reading the rendered DOM; scrolling the browser itself
  performs so the site loads more; reading replies already loaded.
- FORBIDDEN in safe mode (enforced in code, not just prose): direct
  HTTP fetch to a content URL outside the browser (no such tool
  exists); synthetic/arbitrary JS evaluation (no generic eval tool
  exists — all JS is fixed server-side strings); navigate-to-extract
  (`browser_safe_collect` refuses a `url` argument while safe is on);
  reading other tabs; clicks to force-load hidden content
  (`browser_safe_collect` is scroll-only).
- Provenance: `browser_read`, `browser_read_replies` and
  `browser_safe_collect` stamp `provenance: "live-dom"` + `safe_mode`
  on every content result. The mining layer (`mayo-mining` collect)
  can demand that stamp with its DOM-provenance gate
  (`require_dom_provenance=True`, or env
  `MINING_REQUIRE_DOM_PROVENANCE=1`; gate default OFF so existing
  CSV/batch pipelines keep working).
- Off switch: `BROWSER_SAFE_SCRAPE=0` (persistent, needs a server
  respawn) or `browser_safe_mode` `set='off'` for the running process
  only. With safe mode off, `browser_safe_collect` accepts `url`
  (navigates first) and `force_expand` — and labels the result
  `safe_mode=false`.

The intended order for a feed task: `browser_open` → `browser_wait`
until `ready=true` → `browser_read` / `browser_scroll` →
`browser_click_post` for a post's detail + replies →
`browser_read_replies` for the full structured reply list →
`browser_back` to the feed. Don't skip `browser_wait`, and don't read two seconds after a
scroll. For a whole feed, use `browser_scroll_to_end` instead of guessing
a scroll count; for a menu or button the DOM tools cannot reach, use
`browser_screenshot` → `browser_locate` → a physical human-input click.

## Platforms

| Platform | Status | Notes |
| --- | --- | --- |
| Linux | **Tested** | The setup this was built and verified on (Hermes 0.23.1, Chrome 145). |
| Windows | Expected to work, **untested** | Pure Python stdlib, no Unix-only calls (the file lock degrades to a no-op). Use the Windows paths in "Quick start", `python` instead of `python3`, and `scripts/kill_mcp_servers.ps1` (also untested — Task Manager is the fallback). |
| macOS | Expected to work, **untested** | Same Unix layout and flags as Linux. |

If you try Windows or macOS, please open an issue with what happened
— good or bad — so this table can say "tested" honestly.

## Configuration

- **`BROWSER_CDP_URL`** (environment variable, default
  `http://127.0.0.1:9222`). Set it if your Chrome listens on another
  port or host. The MCP server reads it; the gateway's own browser
  tools read the same variable.
- **`BROWSER_SAFE_SCRAPE`** (environment variable, default `1` =
  safe mode ON). Set to `0` to turn safe-scrape off persistently
  (server respawn needed). See "Safe-scrape mode" above; the mining
  side has its own gate, `MINING_REQUIRE_DOM_PROVENANCE` (default off).
- **Hook allow-list.** `ALLOW_MARKERS` at the top of
  `browser-enforce.py` lists the substrings that let a `browser_exec`
  call through. The defaults cover a scraper browser extension
  (`__scraperExt`, `scraper-bridge`). No such extension? Empty the
  tuple to block all `browser_exec`, or replace the markers with your
  own extension's global (e.g. `window.__myExt`). Edit the script, then
  restart the gateway (hooks load at start, and the allowlist records
  the script's mtime).
- **Tab keep-list.** `~/.config/browser-tools/keep-tabs.txt`, one
  pattern per line. Matching tabs are spared from cleanup.

## Upgrading

A running Python process never re-reads its file. Redeploy is always
three steps when the tool surface changes (a tool added, removed, or
renamed): replace the file, kill the old server processes, **and**
re-discover the server in the gateway — then verify.

```bash
bash scripts/kill_mcp_servers.sh        # Linux / macOS
```

On Windows, run `scripts/kill_mcp_servers.ps1` from PowerShell, or end
the task in Task Manager. **Do not `pkill -f ambient-browser-mcp.py`
inline, and do not kill by PID inline.** Your own shell's command line
contains the pattern, so you can kill your own SSH session. The script
file has a clean command line, which is the whole trick. The worker
spawns a fresh server on the next session — but a fresh server process
is NOT a fresh registration: the Hermes gateway registers an MCP
server's tool list ONCE, at gateway start, and a stdio respawn never
re-lists/re-registers tools. Killing the child alone only restarts the
transport; a tool added after gateway start stays invisible to agents
(and to `tool_search`, which reads the same registry) until the gateway
re-discovers the server — gateway restart / reconcile. That exact gap
cost Round 4 three vague runs: `browser_cdp_click` (v1.4.1) smoked
PASS on a fresh spawn while the gateway registry still served the
22 pre-deploy tools.

Verify every deploy that changes the tool surface, BEFORE any agent
run:

```bash
python3 scripts/mcp_registration_check.py   # exit 0 = live == cache == registry
```

Exit 2 means STALE (live tools/list disagrees with the cache/registry)
— do not run agent browser work until re-discovery and a re-run of
this check pass.

## Troubleshooting

- **Tools not found.** Restart the gateway (MCP config is read at
  start; the tool registry is built once at gateway start, so a tool
  added after start stays unregistered until then — see "Upgrading").
  Confirm with `python3 scripts/mcp_registration_check.py` (exit 0).
  Then check the server starts by hand:
  `echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' |
  python3 ~/.local/share/browser-tools/ambient-browser-mcp.py` — it
  should answer with `serverInfo`.
- **Hook never fires.** Check the allowlist entries (per-profile file
  *and* global), then restart the gateway. A skipped hook is logged by
  the gateway as "not allowlisted".
- **Hook blocks a legitimate call.** The call's text did not contain an
  allow-list marker. Add the marker to `ALLOW_MARKERS` (see
  "Configuration").
- **Empty reads / 0 articles.** The page had not rendered yet. Use
  `browser_wait` with the right selector (`article` for X,
  `a[href*="/post/"]` for Threads, `div[role="article"]` for Facebook,
  `a[href*="/watch?"]` for YouTube) and read again after a few seconds.
  Heavy-JS feeds (notably Facebook) can stay thin — that is a tool
  limitation, not a hook failure.
- **Two browsing sessions fight over the tab.** By design there is one
  shared managed tab. Run browsing tasks one at a time.
- **Chrome dead after a reboot.** Check CDP first (`curl
  http://127.0.0.1:9222/json/version`); if it fails, restart Chrome the
  way you normally do — never from an agent session.

## Tab hygiene (v1.3.5)

Agents must close tabs **before** and **after** using the browser —
leftover tabs grow RAM and cause collisions. The server enforces it:

- **Before:** on first use, an orphan sweep closes agent tabs recorded
  in the tab state whose owner process is dead (a killed server never
  runs exit cleanup). Never touches keep-list matches, the visible tab,
  or the last page tab.
- **After:** `browser_done` (and server exit) closes the server's own
  tab, tabs it opened, dead-owner orphans, and unattributed background
  tabs that appeared after the snapshot. It returns the **CDP-verified
  remaining tab list** — the agent reports `remaining`, never claims
  closure it did not verify.
- **Dre's tabs are protected** by three rules: tabs open before the
  snapshot (`tabs_before`), the currently-visible tab (the one Dre is
  looking at), and `~/.config/browser-tools/keep-tabs.txt` — one URL
  pattern per line, the explicit registry for tabs that must survive
  (pinned tabs cannot be seen via CDP, so register them here).

## Limits

Be aware of these before you rely on it:

- The hook steers browsing **only when the model attempts
  `browser_exec`**. A model that answers from `web_search` instead of
  opening the browser is never redirected — the hook cannot make the
  model *want* to browse. If the model has a specialist tool (for
  example a YouTube API server) it will use that instead, which is
  usually fine.
- The tools are deterministic; the model's *choices* are not. This
  package moves the browsing mechanics into code. It does not make the
  model smart.
- One managed tab is shared by all sessions. Concurrent browsing
  sessions will interfere with each other.
- CDP is unauthenticated localhost. Keep the debugging port on
  loopback; never expose it.
- Windows and macOS are expected to work but untested (see
  "Platforms").

## Test

`tests/test_unit.py` — pure-function tests, no Chrome needed (wall
detection, scroll-to-end stop logic, reply dedupe/truncation, locate
arguments, protocol handling). Run: `python3 tests/test_unit.py`.

`tests/test_live.py` drives the MCP server through YouTube, Facebook,
Gemini and Google. It needs a running Chrome with CDP on
`http://127.0.0.1:9222` (or `BROWSER_CDP_URL`) and prints each raw
result — exit 0 only if all pass.

LinkedIn (v1.5.0) is read-only: `browser_safe_collect` runs a semantic
SDUI extractor (feed/permalink/profile/search/jobs/connections, DOM
already rendered only), and labelled clicks for post/comment/share/DM/
connect/apply on linkedin.com are refused server-side (D40;
add-connection only when the owner asks separately).

`tests/test_linkedin_150.py` + `tests/test_linkedin_harvest.mjs` cover
the LinkedIn guard/extractor offline (synthetic fixtures).
`tests/test_live_enhance.py` drives the v1.2.0 tools live: scroll-to-end
on a finite page, structured replies on a real X post, locate +
screenshot, and wall detection (positive on a login page, negative on a
normal page). Same Chrome/CDP requirement; exit 0 only if all pass.

## License

MIT, see `LICENSE`.
