# hermes-ambient-browser

Give your Hermes agents a real browser they actually use — one persistent,
already-logged-in Chrome profile, driven by deterministic tools, with no
instructions in any prompt, soul file, or skill.

The idea: the smarts move out of the model and into the tools. The agent
does not decide *how* to browse. It calls a tool with simple arguments
(`browser_open`, `browser_wait`, `browser_read` …) and all browser logic
runs in code. An enforcement hook makes sure general browsing goes through
those tools instead of the generic `browser_exec` — while a sanctioned
workflow (for example a scraper extension) keeps working untouched.

## Why this exists

Three facts, all verified against Hermes 0.23.1 source and live Discord
sessions:

1. **Plugin tools do not reach Discord agents.** Discord sessions run in
   a managed safe worker, and the safe worker strips *all* plugin toolsets
   by design (`session_policy.py`: "Plugin toolsets are user
   customizations; the safe worker never imports them"). A plugin can
   register browser tools all day — the agent never sees them. MCP
   servers are different: the worker connects the profile's configured
   MCP servers itself, and MCP toolsets are not plugin toolsets. So the
   working route is an MCP server, not a plugin. (This repo still ships
   the plugin for hosts where plugin toolsets do load — the MCP server is
   the route that works everywhere.)
2. **Availability is not selection.** The tools can sit in the catalog and
   the model still picks `browser_exec` — or `web_search` — for a vague
   task ("what's trending today?"), because `tool_search` is lexical and
   habit wins. The enforcement hook closes that gap: it blocks
   `browser_exec` for general browsing and tells the model, in the block
   message, exactly which tools to use instead.
3. **`browser_exec` invites invented code.** Given a free-form browser
   task, a weak model writes harness code from memory (`from
   playwright…`, `from agent_helpers…`), misreads a slow feed as a login
   wall, and leaves tabs behind. Deterministic tools remove the whole
   class of failure.

## What's inside

| File | What it is |
| --- | --- |
| `ambient-browser-mcp.py` | The MCP server (stdio, pure Python stdlib). 8 deterministic browser tools over CDP to your already-running Chrome. **This is the component that matters.** |
| `browser-enforce.py` | A `pre_tool_call` shell hook. Allows `browser_exec` only for allow-listed calls (by default: a scraper extension); blocks everything else with a redirect to the MCP tools. |
| `plugin/` | The same 8 tools as a Hermes plugin (`ambient_browser`). Inert in Discord sessions (see above) — included for completeness and for hosts that load plugin toolsets. |
| `scripts/kill_mcp_servers.sh` | Kills stale MCP server processes before a redeploy. Use this, not `pkill -f` (see below). |
| `tests/test_live.py` | Live smoke test: YouTube, Facebook, Gemini, Google through the MCP server. Needs a running Chrome with CDP. |

## The one rule that matters: one profile, never switch

Everything here assumes **one persistent Chrome profile** that stays
running and stays logged in to the sites the agents need (X, Threads,
Facebook, Gemini, Google, …). The agents share that single profile
through one managed tab. Do not rotate profiles, do not launch a second
Chrome, do not log the agents in anywhere else. If the profile changes,
every login — and the whole point — is gone.

## Requirements

- Hermes ≥ 0.23 (MCP servers + shell hooks).
- One Chrome (or Chromium) always running with remote debugging:
  `--remote-debugging-port=9222 --remote-debugging-address=127.0.0.1`
  (or another port — the server reads `BROWSER_CDP_URL`, default
  `http://127.0.0.1:9222`). The Chrome profile must already be logged in
  to the sites you need.
- Python 3 (stdlib only — no third-party packages, no Node, no npm).
  Hermes' own interpreter ships no `websockets`/`requests`, so the server
  implements its minimal WebSocket client with `socket` + `struct`.
- Linux (the paths below assume a Unix home directory).

## Install

### 1. Chrome

Start Chrome once with the flags above, log in to the sites you need,
and leave it running. A systemd user service is the usual way to keep it
up across reboots; the exact unit is up to you — the only contract is
"CDP answers on `127.0.0.1:9222`".

### 2. MCP server

```bash
mkdir -p ~/.local/share/browser-tools
cp ambient-browser-mcp.py ~/.local/share/browser-tools/
chmod +x ~/.local/share/browser-tools/ambient-browser-mcp.py
```

In **every** profile that should browse, add to
`~/.hermes/profiles/<profile>/config.yaml`:

```yaml
mcp_servers:
  ambient_browser:
    command: python3
    args: ["/home/<user>/.local/share/browser-tools/ambient-browser-mcp.py"]
```

The server name (`ambient_browser`) is free to change — with one hard
rule: it must **not** equal the name of any plugin toolset. A colliding
name gets stripped by the safe worker along with the plugin.

### 3. Enforcement hook (recommended)

```bash
cp browser-enforce.py ~/.hermes/agent-hooks/
chmod +x ~/.hermes/agent-hooks/browser-enforce.py
```

In **every** profile's `config.yaml`, under `hooks: pre_tool_call:`,
add:

```yaml
    - matcher: "browser_exec"
      command: "/home/<user>/.hermes/agent-hooks/browser-enforce.py"
      timeout: 10
```

Then register consent in each profile's
`shell-hooks-allowlist.json` (and the global one at
`~/.hermes/shell-hooks-allowlist.json`):

```json
{ "event": "pre_tool_call",
  "command": "/home/<user>/.hermes/agent-hooks/browser-enforce.py",
  "approved_at": "<current UTC time>",
  "script_mtime_at_approval": "<the script file's mtime>" }
```

The allowlist gate is the `(event, command)` pair; the mtime is
metadata. If the hook is skipped at runtime, the allowlist entry is the
first thing to check.

**Adapting the hook.** `ALLOW_MARKERS` at the top of the script lists
the substrings that let a `browser_exec` call through. The defaults
cover a scraper browser extension (`__scraperExt`, `scraper-bridge`).
If you run no such extension, empty the tuple to block all
`browser_exec`; if yours uses a different global, put it there
(e.g. `window.__myExt`). `computer_use` is not matched by the hook —
it stays available as the desktop fallback.

### 4. Restart the gateway

```bash
hermes -p default gateway restart --all
```

Hooks load at gateway start; the MCP server is spawned fresh per
session by the worker. A reboot works too.

### 5. Verify

In a new Discord session, ask the agent to search its tools for
`browser_open` — the 8 tools `mcp__ambient_browser__*` should appear.
Then give it a vague task with no method words, e.g. *"have a look at X
and tell me what's trending today, top 3, don't like/post/comment"*.
What to look for:

- The agent uses `browser_open` → `browser_wait` → `browser_read` /
  `browser_scroll` / `browser_click_post` — never `browser_exec`.
- If it does try `browser_exec`, the hook blocks it and the agent reads
  the redirect and switches to the MCP tools. Blocks are logged to
  `~/.local/share/browser-tools/hook-browser-enforce.log`.
- MCP calls are logged to
  `~/.local/share/browser-tools/ambient-browser-mcp.log`.

## The tools

All 8 operate on **one managed tab** in the persistent Chrome. Tab
hygiene runs inside every call: tabs the agent created are closed
afterwards, surplus blank tabs are closed, and **your own tabs are never
touched**. A keep-list at `~/.config/browser-tools/keep-tabs.txt` spares
matching tabs.

| Tool | Does |
| --- | --- |
| `browser_open(url)` | Navigate the managed tab to a full `https` URL. Returns title + URL after load. |
| `browser_wait(selector, timeout_s)` | Poll until the selector matches content (default `article`, up to 60 s). Returns count + `ready`. Feeds need this — reading instantly returns 0 articles. |
| `browser_scroll(times)` | Scroll the managed tab, report the article count. |
| `browser_click_post(index)` | Open a feed post's detail page (navigates to the post URL, no synthetic click) with its replies. Knows X (`/status/`), Threads (`/post/`), YouTube (`/watch?`, `/shorts/`), Facebook (`/posts/`), Reddit (`/comments/`). |
| `browser_read()` | Title + URL + body text of the managed tab. |
| `browser_click(text)` | Click a button/link by visible text — or by `aria-label`/`title` for icon-only buttons (e.g. Gemini's send button). Reports a disabled button honestly instead of fake success. |
| `browser_type(text, submit)` | Type into the first visible text field (or an explicit selector) via CDP `Input.insertText`, so React-controlled fields pick it up. `submit=true` presses Enter. After submitting a chat prompt, the answer takes seconds — read again, don't conclude failure from the first read. |
| `browser_back()` | Go back one page in the managed tab. |

Intended order for a feed task: `browser_open` → `browser_wait` until
`ready=true` → `browser_read` / `browser_scroll` → `browser_click_post`
for a post's detail + replies → `browser_back` to the feed. Do not skip
`browser_wait`, and do not read two seconds after a scroll.

## Upgrading the server

A running Python process never re-reads its file. Redeploy is always
two steps: replace the file **and** kill the old server processes.

```bash
# on the host, via a script file (see below)
bash scripts/kill_mcp_servers.sh
```

**Do not `pkill -f ambient-browser-mcp.py` inline, and do not kill by
PID inline.** Your own shell's argv contains the pattern, so you can
kill your own SSH session. The script file has a clean argv, which is
the whole trick. The worker spawns a fresh server on the next session.

## Troubleshooting

- **Tools not found (`not_found` / no `mcp__ambient_browser__*`).**
  Gateway restart (the MCP config is read at start). Then check the
  server starts by hand: `echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' | python3 ~/.local/share/browser-tools/ambient-browser-mcp.py` should answer with `serverInfo`.
- **Hook never fires.** Check the allowlist entries (per-profile file
  *and* global), then restart the gateway. A skipped hook is logged by
  the gateway as "not allowlisted".
- **Hook blocks a legitimate call.** The call's text did not contain an
  allow-list marker. Add the marker to `ALLOW_MARKERS` (and restart the
  gateway if you edit the script — hooks are loaded at start, and the
  allowlist records the script's mtime).
- **Empty reads / 0 articles.** The page had not rendered yet. Use
  `browser_wait` with the right selector (`article` for X,
  `a[href*="/post/"]` for Threads, `div[role="article"]` for Facebook,
  `a[href*="/watch?"]` for YouTube) and read again after a few seconds.
  Heavy-JS feeds (notably Facebook) can stay thin — that is a tool
  limitation, not a hook failure.
- **Two browsing sessions fight over the tab.** By design there is one
  shared managed tab. Run browsing tasks sequentially.
- **Chrome dead after a reboot.** The daemon is only as reliable as
  whatever keeps Chrome up. Check CDP first (`curl
  http://127.0.0.1:9222/json/version`); if it fails, restart Chrome the
  way you normally do — never from an agent session.

## Honest limits

- The hook enforces the browsing path **only when the model attempts
  `browser_exec`**. A model that answers from `web_search` instead of
  opening the browser is never redirected — the hook cannot make the
  model *want* to browse. If the model has a specialist MCP (e.g. a
  YouTube API server) it will use that instead, which is usually fine.
- The tools are deterministic; the model's *choices* are not. This
  package moves the browsing mechanics into code. It does not make the
  model smart.
- One managed tab is shared by all sessions. Concurrent browsing
  sessions will interfere with each other.
- CDP is unauthenticated localhost. Keep the debugging port on
  loopback; never expose it.

## License

MIT — see `LICENSE`.
