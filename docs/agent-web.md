# Opt-In Agent Extensions: Safe Web Fetch/Search, `SKILL.md` Skills & Stdlib MCP Client

B-Line's built-in agent extensions (`scripts/bline_agent_web.py`, `scripts/bline_mcp_lib.py`, `scripts/ui/agent-web.js`) add **opt-in** web fetch, polite web search, read-only `SKILL.md` skills, and a stdlib-only MCP client using Python 3 standard library only (zero Node/npm/pip packages, works under `python3 -I`).

**Everything is OFF by default.** Unless the host administrator explicitly enables `"enabled": true` and each individual capability in `$BLINE_HOME/agent.json` (regular file, mode `0600`, or `--agent-config`), zero web/skill/MCP tools register, `GET /ui/api/skills` returns HTTP `403`, zero MCP processes spawn, zero background threads run, and `/v1/*` passthrough adds zero overhead.

## Configuration (`$BLINE_HOME/agent.json`, mode `0600`)

The browser UI can **never** enable web access, skills, or MCP servers. Group- or world-writable or symlinked config files are refused (fail-closed).

```json
{
  "enabled": true,
  "workspaces": ["/home/me/projects/demo"],
  "web_fetch": false,
  "web_allowed_domains": [],
  "web_fetch_max_bytes": 1048576,
  "web_fetch_timeout_s": 15,
  "web_fetch_max_redirects": 5,
  "web_search": "off",
  "web_search_url": null,
  "web_search_api_key_file": null,
  "web_search_header": "Authorization",
  "web_search_max_results": 8,
  "web_search_min_interval_s": 2.0,
  "web_search_cooldown_s": 60.0,
  "skills_enabled": false,
  "skills_max_bytes": 131072,
  "mcp_config": null,
  "mcp_timeout_s": 60,
  "mcp_idle_timeout_s": 300,
  "mcp_max_result_chars": 32768
}
```

## 1. Safe Web Fetch (`web_fetch`)

- **Default OFF** (`"web_fetch": false`).
- **SSRF gate (exact parity with C++ `src/util/fetch.cpp`):**
  - Allows `http://` and `https://` only; rejects `file://`, `ftp://`, `gopher://`, `javascript:`, `data:`, control characters, and embedded URL credentials (`user:pass@host`).
  - Blocks loopback (`127.0.0.0/8`, `::1`), unspecified (`0.0.0.0/8`, `::`), private RFC 1918 (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), link-local (`169.254.0.0/16`, `fe80::/10`), cloud metadata (`169.254.169.254`, `100.100.100.200`, `fd00:ec2::254`), CGNAT (`100.64.0.0/10`), unique-local (`fc00::/7`), deprecated site-local (`fec0::/10`), multicast, documentation/benchmarking/reserved ranges, Teredo (`2001::/32`), local-use NAT64 (`64:ff9b:1::/48`), zone-scoped IPv6, and IPv4 embedded inside IPv6 (`::ffff:0:0/96`, `::/96`, `64:ff9b::/96`, `2002::/16`).
  - **Pinned-IP dialing:** Resolves DNS once per hop and connects directly to the vetted IP socket (wrapping TLS with `server_hostname` for SNI/certificate verification), preventing DNS rebinding.
  - **Redirect re-checks:** Manually follows up to `web_fetch_max_redirects` redirects and re-runs scheme, domain allow-list, DNS, and SSRF checks on every hop. The admin-origin SSRF exemption applies to **hop 0 only**, so a bounce-back redirect (`public host` → `127.0.0.1` again) is still blocked, and a redirect to a host the chat never approved is refused (`redirect_unapproved_host`) before any DNS lookup or connection.
  - **Optional domain allow-list (`web_allowed_domains`):** Exact hostnames (`"docs.python.org"`) or subdomain suffixes (`".python.org"`).
  - **Caps & sanitization:** `Accept-Encoding: identity` (no zip bombs), streaming byte cap (`web_fetch_max_bytes`), deadline timeout, binary content rejection, `<script>`/`<style>`/`<svg>` stripping via stdlib `HTMLParser`, active-key redaction, and output truncation.
- **Ask approval is scoped per host for `web_fetch`, once per chat for `web_search`:** the first `web_fetch` to a host in a chat pauses on an Ask card showing the exact target URL; approving it covers **that host in that chat only** — any other host still asks, and a cross-host redirect to an unapproved host is refused (`redirect_unapproved_host`) with zero DNS and zero requests to it. `web_search` approval is separate and grants `web_search` only for that chat (never `web_fetch`). Invalid/SSRF targets — including every IPv4 shorthand form such as `169.254.43518`, `127.65537`, `0x7f.0x010001` — are rejected in `prepare()` with **zero DNS** before any approval card is shown.

## 2. Polite Web Search (`web_search`)

- **Default OFF** (`"web_search": "off"`).
- Supported modes:
  - `"ddg"` — zero-key DuckDuckGo HTML search with minimum request pacing (`web_search_min_interval_s`), bounded TTL cache, per-turn loop guard (`web_search_max_per_turn`) & identical-query guard, and immediate cooldown (`web_search_cooldown_s`) on HTTP 429/403/503/202 or CAPTCHA/bot-challenge pages (never attempts to solve or bypass challenges).
  - `"searxng"` — admin-configured local/trusted SearXNG JSON endpoint (`web_search_url`, e.g. `http://127.0.0.1:8088/search`).
  - `"custom"` — admin-configured JSON search endpoint (`web_search_url`) with optional mode-`0600` `web_search_api_key_file` sent **only** in an HTTP request header (`web_search_header`, default `Authorization: Bearer ...`), never in URL query strings or logs, and redacted from outputs.

## 3. Read-Only `SKILL.md` Skills (`load_skill` & `/ui/api/skills`)

- **Default OFF** (`"skills_enabled": false`).
- Reads Markdown instructions strictly from `$BLINE_HOME/skills/<slug>/SKILL.md` (same frontmatter + Markdown format as B-Line's repo `skills/`).
- **Kernel-enforced jail:** Strict slug grammar (`^[a-z0-9][a-z0-9_-]{0,63}$`), Linux `openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_MAGICLINKS)` with step-by-step `O_NOFOLLOW` fallback, `O_NONBLOCK` + `fstat` regular-file check, size cap (`skills_max_bytes`), binary rejection, and **zero code execution**.
- **Web UI & API:**
  - `GET /ui/api/skills` and `GET /ui/api/skills/<slug>` require `Authorization: Bearer <key>` checked before reading anything, carry the exact `/ui` security headers and CSP, return `403` when disabled, and never expose host paths.
  - Toggleable composer chips appear in `/ui` only when skills are enabled and present; replies using composer skills or `load_skill` display `"Used skill: <name>"` badges underneath.

## 4. Stdlib MCP Client (`scripts/bline_mcp_lib.py`)

- **Default OFF** (`"mcp_config": null`). Set `"mcp_config": "/path/to/mcp.json"` (or `true` for `$BLINE_HOME/mcp.json`, mode `0600`).
- Reads Claude Desktop's `{"mcpServers": {...}}` shape (per-server `"disabled": true` skips an entry):

```json
{
  "mcpServers": {
    "local-tool": {
      "command": "python3",
      "args": ["/path/to/server.py"],
      "env": {"MY_OPT": "1"}
    },
    "remote-http": {
      "url": "http://127.0.0.1:8096/mcp",
      "headers": {"Authorization": "Bearer ..."}
    }
  }
}
```

- **Transports:** Stdio (newline-delimited JSON-RPC 2.0 in its own process group; never `shell=True`) and Streamable HTTP (`POST` supporting both `application/json` and `text/event-stream` responses, `Mcp-Session-Id`, `MCP-Protocol-Version`, and `DELETE` on close; legacy `"type": "sse"` is rejected).
- **Zero idle cost:** Zero MCP child processes and zero background threads exist at startup. Stdio servers start lazily on first discovery/call and stop automatically after `mcp_idle_timeout_s` (default 5 min) of inactivity, exiting the reaper thread when no stdio server is active.
- **Environment scrubbing & redaction:** Inherited process variables matching `BLINE_TAG` or containing `KEY`, `TOKEN`, `SECRET`, `PASSWORD`, `CREDENTIAL`, or `AUTH` are stripped before applying explicit `mcp.json` server `env`. Active API keys and MCP auth headers are redacted from tool outputs and errors.
- **Ask approval & namespacing:** Every MCP tool is exposed as `mcp__<server>__<tool>` (`read_only=False`, `requires_approval=True`) so Chat and Plan modes never invoke MCP tools and Ask mode requires explicit approval before every call, with per-call timeouts and output truncation.

## Credits

The once-per-chat web approval flow (`strata-gate.mjs`), polite DuckDuckGo pacing/cooldown and loop guards (`web-search-ddg.mjs`, `turn-guard.mjs`), stdlib JSON-RPC 2.0 MCP stdio + Streamable HTTP client design (`terminal/serve/mcp.py`), `"Used skill"` reply badges (`skills-used.mjs`), and subprocess environment secret scrubbing (`SAFETY.md`) adapt ideas from Niko1221's [Strata](https://github.com/Niko1221/Strata) (MIT). B-Line omits Strata's Playwright browser MCP, cloud proxies, unconfined modes, and Node/Tauri runtime.
