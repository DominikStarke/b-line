# Opt-In Built-In Agent & Workspace Tools

B-Line's web page (`/ui`) includes an **opt-in** agent loop with strictly jailed workspace file tools.

**Everything is OFF by default.** Unless the administrator explicitly enables it on the host machine in `$BLINE_HOME/agent.json` (mode `0600`) or passes `--agent-config`, zero tools register, every `/ui/api/agent/*` route returns HTTP `403`, zero background threads run, and `/v1/*` passthrough has zero added cost.

## Security Model

- **Admin-only opt-in:** The browser UI can **never** enable agent tools, add or change workspace folders, or turn on shell/code execution. `GET /ui/api/agent/config` is strictly read-only and exposes workspace aliases/basenames only (never host absolute paths or keys).
- **Explicit workspace allow-list:** Tools only touch directories explicitly listed in `agent.json` (`workspaces`). The root folder `/`, `$HOME` itself, and hard-denied paths cannot be allow-listed.
- **Kernel-enforced path jail:** Every file and directory open runs inside `WorkspaceJail` (`scripts/bline_agent_lib.py`):
  - Rejects `..`, null bytes, backslashes, and absolute paths outside allow-listed workspaces.
  - Uses Linux `openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_MAGICLINKS)` with a step-by-step `O_NOFOLLOW` fallback when `openat2` is unavailable.
  - Opens files with `O_NONBLOCK` and checks `fstat()` for regular files only (refuses symlinks, FIFOs, sockets, and devices).
  - Hard-denies `$BLINE_HOME`, the API key file, `agent.json`, `~/.ssh`, `~/.gnupg`, `.git/hooks`, `/proc`, `/sys`, and `/dev`.
  - Atomic writes (`O_CREAT | O_EXCL | O_NOFOLLOW` temp file in the verified parent `dir_fd`, `fsync`, `os.replace`) with a SHA-256 pre-image conflict check between Ask preview and write execution.
- **No shell by default:** Zero shell or subprocess tool is registered. File tools use direct Python I/O only. Even if `"shell": true` or `"run_code": true` is placed in `agent.json`, the server fails closed and refuses execution.
- **Size and loop limits:** Reads and writes are capped (`max_read_bytes`, `max_write_bytes`, default 512 KiB each), tool outputs are capped (`max_tool_output_chars`, default 32 KiB), and turns cap at `max_rounds` (default 12) with a final `tool_choice: "none"` wrap-up, a 2-retry malformed-tool nudge, and a 3-identical-failure loop stop.
- **Key safety & CSP:** All `/ui/api/agent/*` routes require `Authorization: Bearer <key>` checked via `hmac.compare_digest` before reading any request body (never query strings, never logs, never DOM/storage). Tool outputs and error messages redact the active API key (`(hidden)`). Security headers and CSP are unchanged from `/ui`.
- **Zero idle cost:** `--no-ui` skips loading `bline_agent_lib.py` completely (`404`). With `/ui` on and agent off, zero agent threads run. Even with agent enabled, zero background threads exist between turns.

## Modes

Once enabled on the host, the Chat composer shows a mode switch (always defaulting to **Chat**):

| Mode | Tools exposed | Write behavior |
|---|---|---|
| **Chat** *(default)* | None (direct `POST /v1/chat/completions`) | No tools |
| **Plan** | `list_dir`, `read_file`, `grep_text`, `find_files` | Read-only; any write or unknown tool call is refused |
| **Ask** | All 6 workspace tools | Every `write_file` and `patch_file` pauses on an inline unified-diff card until you click **Approve write** or **Deny**; unattended cards auto-deny at `approval_timeout_s` |

## Enabling via `bline-ctl.sh`

Use the admin CLI on the host (writes `$BLINE_HOME/agent.json` with mode `0600` atomically):

```bash
# Check current state (default OFF)
scripts/bline-ctl.sh agent status

# Enable agent tools for one project folder
scripts/bline-ctl.sh agent enable /home/me/projects/demo

# Add another workspace folder or remove one
scripts/bline-ctl.sh agent allow /home/me/projects/docs
scripts/bline-ctl.sh agent revoke /home/me/projects/docs

# Turn agent tools back off
scripts/bline-ctl.sh agent disable

# Restart B-Line to pick up changes
scripts/bline-ctl.sh restart
```

Or pass `--agent-config /path/to/agent.json` directly to `scripts/bline-router.py` or `scripts/bline-ui.py`.

Example `$BLINE_HOME/agent.json` (`chmod 600` — group- or world-writable files are refused):

```json
{
  "enabled": true,
  "workspaces": ["/home/me/projects/demo"],
  "web_fetch": false,
  "web_search": "off",
  "mcp_config": null,
  "max_rounds": 12,
  "approval_timeout_s": 300
}
```

## Workspace Tools

- `list_dir(path=".", workspace=None, max_entries=200)` — list directory entries inside the workspace.
- `read_file(path, workspace=None, start_line=1, end_line=...)` — read UTF-8 text with line numbers (rejects binary files and files over `max_read_bytes`).
- `grep_text(query, path=".", workspace=None, regex=False, case_sensitive=True, glob=None, max_matches=100)` — literal or regex text search (skips symlinks, `.git`, and binary files).
- `find_files(pattern="*", path=".", workspace=None, max_results=200)` — glob search inside the workspace (skips symlinks and `.git`).
- `write_file(path, content, workspace=None)` — create or overwrite a UTF-8 file (Ask approval + diff preview required; blocked in Plan mode).
- `patch_file(path, old_text, new_text, replace_all=False, workspace=None)` — exact text replacement inside an existing UTF-8 file (Ask approval + diff preview required; blocked in Plan mode).

## HTTP Routes

All `/ui/api/agent/*` routes require `Authorization: Bearer <key>` (checked before body read) and carry the same `UI_SECURITY_HEADERS` as `/ui`:

- `GET /ui/api/agent/config` — read-only capability and workspace alias view (`403` when disabled, `405` on non-GET/HEAD).
- `POST /ui/api/agent/turn` — SSE stream (`text/event-stream`) running the multi-round loop against local `/v1/chat/completions` (`turn_start`, `delta`, `usage`, `tool_call`, `approval_required`, `approval_resolved`, `tool_result`, `notice`, `error`, `turn_end`, `[DONE]`, plus `: keepalive` every 15 s while waiting on an Ask card).
- `POST /ui/api/agent/approve` — `{"approval_id": "...", "decision": "approve" | "deny"}` to resolve an active Ask card.
- `POST /ui/api/agent/stop` — `{"turn_id": "..."}` to abort an active turn and cancel any pending Ask card.
- `GET /ui/assets/<name>.js` — static UI JS modules served from a fixed filename allow-list (`theme.js`, `app.js`, `chat.js`, `agent.js`, `agent-web.js`; no traversal).

## Credits

The Plan/Ask pre-execute approval gate, loop/cutoff and malformed-tool retry guards, and subprocess environment secret scrubbing adapt ideas from Niko1221's [Strata](https://github.com/Niko1221/Strata) (MIT). B-Line deliberately omits Strata's unconfined Manual/Bypass modes and shell/admin execution tools.
