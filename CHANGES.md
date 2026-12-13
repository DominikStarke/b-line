# CHANGES

This branch is an unofficial, modified copy of [Xenithium](https://github.com/Niluthon/Xenithium) by Niluthon
(Apache-2.0), based on upstream commit `ab8e45b8573b8d1155edec48ec83b89f03974639` (3 December 2026; rebased from
`8cabdb1e` of 2 December 2026). It adds Qwen4-35B-A3B support and a set of serving changes made while running Xenithium
on Intel Arc Pro B70 cards. `git diff ab8e45b8573b8d1155edec48ec83b89f03974639` shows every change; each changed
upstream file also carries a short notice saying so (Apache-2.0, section 4(b)). Nothing here has been contributed
upstream or is endorsed by Niluthon.

New options are off by default. What applies by default: the Qwen4 behaviour (it only exists for Qwen4 folders:
renderer, span-by-span tokenization, the tokenizer-compat fallback, the markup decode rule, M-RoPE positions for image
rows), the reasoning-field rules
(`"off"`, JSON `false` and `enable_thinking=false` mean no thinking), the uncompressed peer mailboxes
(`XEN_UNCOMPRESSED=peer`), and bug fixes (the spill restore position, the reasoning block handed to the engine). Host
tests (`ctest -L host`, CPU only) cover the items below, except where noted under Tests; the GPU gates were extended
for the new shapes. The flags are listed here and in `xenithium-server --help`; `docs/server-env.md` covers the
settings `scripts/start-server.sh` reads (new: `XEN_PLE_RESIDENT`, `XEN_KV_FP4_QAT`, `XEN_UNCOMPRESSED`,
`XEN_OTHER_SERVER_OK`, `XEN_OTHER_CONTAINERS_OK`). Other new settings are passed as extra arguments or environment
variables.

## 1.0 candidate (rc12 / in progress): built-in chat core, persistent conversations, presets, export/import, and split-asset CSP

- **Web page & server: built-in Chat Core (`scripts/bline_chat_store.py`, `scripts/ui/{index.html,theme.js,app.js,chat.js}`).**
  Upgrades `/ui` into a daily-driver local chat app with Python 3 stdlib only, zero Node/Tauri runtime dependencies, and zero idle threads, shared by both `scripts/bline-router.py` (multi-copy) and `scripts/bline-ui.py` (single-copy). `--no-ui` skips importing `bline_chat_store.py` completely and returns `404` on all `/ui*` routes.
  - **Conversation sidebar & persistence:** collapsible conversation sidebar with New Chat, inline rename, two-click inline delete, Clear all, and instant search across titles, system prompts, and message content (`GET/POST/DELETE /ui/api/chats`, `GET/PUT/DELETE /ui/api/chats/<id>`). On loopback binds (`127.0.0.1` / `localhost` / `::1`), chats persist atomically on disk under `$BLINE_HOME/chats/` (`0700` dirs, `0600` files, temp-file `fsync` + `os.replace` + dir `fsync`, revision conflict backups under `chats/conflicts/`, fail-closed `dir_fd` + `O_NOFOLLOW` + `O_NONBLOCK` + `S_ISREG` symlink/traversal/FIFO jail). On non-loopback shared-key team binds, server disk storage defaults OFF (`403` on writes) and the UI automatically stores chats in browser-local IndexedDB (`bline_chats_v1`) so teammates never share or mix private chats.
  - **System prompts, presets, sampling & context meter:** per-chat system prompt, 4 built-in presets (`Default`, `Concise`, `Coding`, `Reviewer`), custom saved presets (`GET/PUT /ui/api/presets` -> `$BLINE_HOME/presets.json` `0600` on loopback, IndexedDB on non-loopback), collapsible sampling controls (`temperature`, `top_p`, `max_tokens`), Regenerate button, safe Markdown pipe tables and `http(s)`-only `noopener noreferrer` links, and a live context-window meter reading `max_model_len` from `/v1/models`. Keeps `system + first user` pinned so `bline-router.py`'s `sticky_key` reuses KV prefix cache.
  - **Client-side Export/Import:** one-click Markdown (`.md`) and JSON (`.json`) export via client-side `Blob` (zero network) scrubbing local paths, Bearer tokens, `sk_`/`bline_` keys, and the active session key; prototype-pollution-safe JSON import with strict size/field bounds.
  - **Split-asset CSP tightening:** moved all inline JS out of `scripts/ui/index.html` into allow-listed `GET /ui/assets/<name>.js` (`theme.js`, `app.js`, `chat.js`, plus `agent.js` hook), dropping `'unsafe-inline'` from `script-src` and adding `blob:` image support + `form-action 'none'` (`default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`). API key remains strictly in `sessionStorage("bline_api_key")` only (never in `localStorage`, IndexedDB, URLs, logs, chat files, or exports).
  - **Vision & UTF-8 file attachments (`scripts/bline_chat_store.py`, `scripts/bline_ui_lib.py`, `scripts/bline-router.py`, `scripts/ui/{chat.js,index.html}`):**
    - **Modality-aware image attach:** paste, drag-and-drop, or pick PNG, JPEG, or WebP images (magic-byte checked client- and server-side, ≤6 MiB each, max 4 per message) when `/v1/models` lists `"image"` in `architecture.input_modalities`; otherwise the Attach image button stays disabled with a plain `XEN_VISION=1` hint. SVG, HTML, GIF, BMP, and oversized payloads are rejected (`415`/`413`).
    - **UTF-8 text/code file attachments:** paste, drop, or pick UTF-8 text/code files (≤512 KiB each, max 4 per message; rejects NUL bytes and invalid UTF-8 binary files) on any model, rendered as collapsible zero-HTML-sink code cards with Copy button and scrubbed in Markdown/JSON exports.
    - **SHA-256 auth-gated media cache:** `POST /ui/api/media` and `GET/HEAD /ui/api/media/<sha256>.<ext>` check Bearer `_authorized()` before reading bodies or touching disk, store deduplicated images atomically under `$BLINE_HOME/chats/media/` (`0700`/`0600`) with `dir_fd` + `O_NOFOLLOW` + `O_NONBLOCK` + `S_ISREG`, and re-verify magic bytes + SHA-256 on every read so chat JSON stays small (zero raw base64 stored on disk). On non-loopback shared-key binds, server disk media writes are refused (`403`) and browser-local IndexedDB (`bline_chats_v1` `media` store) keeps images private per user. Previews fetch via Bearer into in-memory `URL.createObjectURL(blob)` (revoked on Lock, New Chat, and chat switch) with a click-to-zoom lightbox; `/v1/chat/completions` forwards standard OpenAI `data:` URIs with zero API keys in URLs or logs.
  - **Credits:** atomic file-per-chat persistence with revision conflict backups (`chat-store.mjs`) and the SHA-256 auth-gated media cache (`chat-uploads.mjs`, `MCP_IMAGES.md`) adapt ideas from Niko1221's Strata (`github.com/Niko1221/Strata`, MIT). Strata's Tauri/Node desktop stack and non-local integrations are deliberately not copied.
  - **Tests:** extended `tests/install/test-ui.py` (`lib`, `chat`, `auditor`, `ux` sections) and `tests/install/fake-backend.py` (`--vision`) covering path traversal, symlink escapes, FIFOs, tampered disk media, magic-byte PNG/JPEG/WebP accept vs SVG/HTML/GIF reject, size/count limits, auth-first before body read, loopback disk vs non-loopback IndexedDB media isolation, `data:` URI forwarding, zero keys/base64 in URLs/logs, Bearer-fetched blob previews + revocation on Lock, tighter CSP, and zero HTML sinks.
## 1.0 candidate (rc12 / in progress): opt-in built-in agent loop & jailed workspace tools

- **Web page & server, opt-in: built-in agent loop + jailed workspace tools (`scripts/bline_agent_lib.py`, `scripts/ui/agent.js`, `docs/agent.md`, OFF by default).**
  Zero tools register and every `/ui/api/agent/*` route returns `403` unless the host admin explicitly enables `$BLINE_HOME/agent.json` (`0600`) via `scripts/bline-ctl.sh agent enable <dir>` or `--agent-config`. Works identically on both `scripts/bline-router.py` (multi-copy) and `scripts/bline-ui.py` (single-copy), with `--no-ui` skipping the module completely (`404`) and zero idle threads when off or between turns.
  - **Modes & UX:** **Chat** (default, direct `/v1/chat/completions`, zero overhead), **Plan** (read-only: `list_dir`, `read_file`, `grep_text`, `find_files`; blocks all writes), and **Ask** (adds `write_file`, `patch_file`, pausing before every write on an inline color-coded unified-diff card with Approve/Deny buttons, live timeout countdown, `: keepalive` every 15 s, and automatic deny on timeout). Stable `system + first user` keeps `bline-router.py`'s `sticky_key` hitting the same copy's KV prefix cache across tool rounds.
  - **Fail-closed workspace jail:** canonical path check + Linux `openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_MAGICLINKS)` with step-by-step `O_NOFOLLOW` fallback; `O_NONBLOCK` + `fstat` regular-file check; atomic `dir_fd` writes with SHA-256 pre-image TOCTOU conflict guard; hard-deny list covering `$BLINE_HOME`, key file, `agent.json`, `~/.ssh`, `~/.gnupg`, `.git/hooks`, `/proc`, `/sys`, and `/dev`; zero shell/subprocess tool (fail-closed even if requested in config); active API key redacted from tool outputs/errors; same CSP and security headers. Also adds fixed-allow-list `GET /ui/assets/<name>.js` for split UI modules (`agent.js`).
  - **Credits:** Plan/Ask pre-execute approval gate (`strata-gate.mjs`), 2-retry malformed-tool nudge and 3-identical-failure loop stop / wrap-up guards (`tool-fix.mjs`, `turn-guard.mjs`), and subprocess environment secret scrubbing (`SAFETY.md`) adapt ideas from Niko1221's Strata (MIT). Strata's unconfined Manual/Bypass modes and shell/admin execution tools are deliberately not copied.
  - **Tests:** `tests/install/test-agent.py` (jail traversal/symlink/FIFO/hard-deny/size limits on both `openat2` and `O_NOFOLLOW` fallback, disabled-tool and default-OFF refusals, prompt-injected out-of-jail tool calls, Plan write block, Ask approve/deny/timeout/keepalive/TOCTOU, Stop abort, malformed-tool retry, 3-failure loop stop, max-rounds wrap-up, key redaction, zero idle threads, `bline-ctl.sh agent` CLI, `agent.js` Node/auditor checks).

- **Built-in agent, opt-in (Task 4): safe web fetch/search, read-only `SKILL.md` loader, and stdlib MCP client** (`scripts/bline_agent_web.py`, `scripts/bline_mcp_lib.py`, `scripts/ui/agent-web.js`, `scripts/bline-router.py`, `scripts/bline-ui.py`, `scripts/ui/index.html`; docs: [docs/agent-web.md](docs/agent-web.md)). Everything is **OFF by default** unless `$BLINE_HOME/agent.json` (mode `0600`, or `--agent-config`) explicitly enables it; `--no-ui` skips loading it completely, the `/ui` CSP is unchanged, and zero background threads or MCP processes run when unused or idle.
  - **SSRF-safe `web_fetch` & polite `web_search`:** Mirrors C++ `src/util/fetch.cpp` (blocks loopback, private RFC 1918, link-local, CGNAT, unique-local, multicast, reserved, cloud metadata, and IPv4-in-IPv6 ranges; pins resolved IP per hop to defeat DNS rebinding; re-checks every redirect hop; optional `web_allowed_domains`; byte/timeout caps; clean HTML text extraction). `web_search` supports zero-key DuckDuckGo HTML (with pacing, TTL cache, per-turn/repeat loop guard, and immediate cooldown on 429/CAPTCHA with zero bypass attempts) plus admin-configured SearXNG or custom JSON endpoints (header-only auth from a mode-`0600` file, never in URLs or logs). First web call per chat asks approval in Ask mode; invalid/SSRF URLs are rejected before any prompt.
  - **Read-only `SKILL.md` loader (`$BLINE_HOME/skills/<slug>/SKILL.md`):** Strict slug validation + `openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_MAGICLINKS)` with `O_NOFOLLOW` fallback, size/binary caps, zero code execution, Bearer-gated `GET /ui/api/skills[/<slug>]` (`403` when off), toggleable composer chips, and `"Used skill: ..."` badges under replies.
  - **Stdlib MCP client (`scripts/bline_mcp_lib.py`):** JSON-RPC 2.0 client over stdio (own process group, scrubbed parent env stripping `*KEY*`/`*TOKEN*`/`*SECRET*`/`*PASSWORD*`/`*CREDENTIAL*`/`*AUTH*`/`BLINE_TAG`, never `shell=True`) and Streamable HTTP (`application/json` + `text/event-stream`, session/protocol headers, `DELETE` on close, byte cap) reading Claude Desktop's `mcpServers` JSON format. Starts lazily on first use, reaps idle stdio servers after 5 min (exiting the reaper thread), exposes `mcp__<server>__<tool>` behind per-call Ask approval, and truncates/redacts outputs.
  - **Strata credits:** Ideas adapted from Niko1221's [Strata](https://github.com/Niko1221/Strata) (MIT): once-per-chat web approval (`strata-gate.mjs`), polite DDG pacing/cooldown & loop guards (`web-search-ddg.mjs`, `turn-guard.mjs`), stdlib stdio + Streamable HTTP MCP client (`terminal/serve/mcp.py`), `"Used skill"` reply badges (`skills-used.mjs`), and subprocess env secret scrubbing (`SAFETY.md`). Host tests: `tests/install/test-agent-web.py` + `tests/install/fake-mcp.py`.
## Unreleased

- The opt-in `XEN_MAX_OUTPUT_TOKENS` / `--max-output-tokens` setting caps generated tokens, including reasoning, for Chat Completions, Responses and Completions. The launcher exposes it as **Max output**. `0` disables the cap. (PR #19, TanWeiXuan)
- Docker: `docker/Dockerfile` exposes the `XEN_DEPS_DEBS` build-arg in `deps` and `runtime` for pre-fetched locked PPA `.deb` files (covers only the locked PPA `.deb` files; the Ubuntu and Intel apt packages still need network access or a local apt mirror, and `--volume` is Podman-only). (PR #24, nilo85)
## Unreleased: rows by the drafts' confidence at 9-16 streams, logit(q) bins (both opt-in, environment only)

Off unless set; with both unset the engine behaves as rc10 (same decisions, same tokens). Answers are the same either
way: the target sampler still decides every token, only how many guesses each stream checks per step changes.

- **`XEN_CONF_ROWS_WIDE=1`** (with `--conf-rows` on, DFlash drafter alone, `--step-rows 32`): at 9-16 streams every
  stream drafts 3 and the step's 32 rows go to the guesses most likely accepted, as k streams on 3 or 4 rows and the rest
  on 1 or 2 (today: 1 guess each from 11 streams). The layouts are fixed per stream count (`core/conf_rows.hpp`
  `wide_layouts`: today's n x 2 and {3, 4} / {1, 2} rows with k near the budget; 7-13 per count (90 in all), step graphs recorded at
  warm-up after the default ones, only recorded layouts are taken). The pick is the existing one (most expected tokens
  per ms of the update, `conf::pick`); `XEN_CONF_EXTRA_MS` (default 0.5) is the estimate of the second drafter pass these
  steps run. Replay: +4 to +10 % tokens per second at 9-16 streams; unmeasured on cards.
- **`XEN_CONF_LOGIT_BINS=1`**: the per-position acceptance table is binned on logit(q) (16 bins over [-4, 9]) instead
  of q (10 bins). Also applies to the 7-8 stream layouts.
- Host tests: new gate `conf-rows-host` (bins vs the simulator's table, layout tables and 80 picks vs the simulator,
  row-budget invariants, the default path against the old loop on 4,000 random cases) and `test-server` cases at 16 slots
  (off / wide / wide + logit bins == each request alone, token for token).

## Unreleased (c587): opt-in test-time MoE top-k with per-token norm calibration (qwen38)

Off by default; unset, the route and every output are as before. `XEN_MOE_TOPK` / `--moe-topk N` (1..16) runs the router
with N routed experts per token instead of the checkpoint's, and `XEN_MOE_TOPK_NORM` / `--moe-topk-norm token_alpha`
rescales the renormalised weights per token by `sum(p of the top-r) / sum(p of the top-k_train)` (Ebing and Glavas,
arXiv 2612.13386, Eq. 4; reported on Qwen4-35B-A3B in sgl-project/sglang#57122). `k_train` comes from the checkpoint. Works in
decode, prompt reading, the drafter verify steps and on one and two cards. See `docs/server-env.md`. Host tests:
`moe-topk-host` (the routing math against a full-softmax double-precision Eq. 4 reference on random logits, the lane
algorithm, default-path bit identity, bounds and refusals) and `moe-topk-env-host` (flags and environment). The GPU gate
`test-moe` runs the route and prompt path at 4 / 12 / 16 experts with and without calibration. No card result yet.

## 1.0 candidate (rc11) (Dec 2026, Eastern, unreleased): no more pauses while the spill index is written, Windows 11 + WSL2 mode, a model table with measured speeds in the installer, Benchmark and Metrics tabs in the web page, a 24 GB card preset, the optional DBlaze-FT drafter

rc11 gives the same answers as rc9 on the default path (the 17 to 32 slot opt-in is off unless set). With KV spill on, the spill index is written on its own thread, so a busy disk no
longer pauses every user. Everything else is opt-in or only for new setups: WSL2 mode only turns on under WSL2 (or with
`XEN_WSL=1`), the installer installs what it installed before unless you pick another row, and the new presets are used
only by name.

- **Engine, opt-in: 17 to 32 slots on one or two cards (`XEN_SLOTS_WIDE=1`, off by default).** More total throughput with
  many users, slower per user above 16 streams because drafting turns off. Needs `XEN_STEP_ROWS=32`; refused with a 16-row step,
  and above 32. Measured (12 Dec, Arc Pro B70, rc9 against the flag): 2 cards 1,178 to 1,248 tok/s in all at 32 users (+5.9 %), 1
  card 810 to 850 (+4.9 %), each user about half as fast. Each extra slot takes about 0.10 GiB per card on one card and 0.05 on two,
  counted from the allocations in the launcher's plan and at load. With the variable unset nothing changes (it is read only
  when `XEN_SLOTS` is above 16 on one or two cards). It is also a normal launcher setting ("17 to 32 slots on one or two cards", under Capacity & memory, off by default). Host tests: `q38-wins-host`, `launch`. Docs: `docs/server-env.md`, the cookbook.
- **Engine: no pause for everyone while the spill index is written** (Tier-2 KV spill on: `--kv-spill-dir`,
  `XEN_KV_SPILL_DIR`, or the installer's copies, which turn it on). rc9 rewrote `<spill dir>/index.bin` after every
  Tier-2 save and waited for its `fsync` on the scheduler thread; with the disk busy that held every user for 1 to 9 s
  (rc9's own 30-minute test: two saves held everyone 2.0 and 2.7 s). The index is now written on its own thread
  (`KvSpillIndexFlusher` in `kv_spill.hpp`): the scheduler only copies the list (memory, no I/O), the thread adds the
  checksum and writes it (temporary file, `fsync`, rename, then an `fsync` of the folder, which rc9 skipped). Saves
  coalesce, so the file always holds one whole index, at most one write behind. Answers, the file's format and the
  reload by record id are unchanged. Measured on 2 x B70, 16 users with spill on and a second program writing to the
  same NVMe for the whole load: 10-second windows with fewer than half the usual decode steps (under 150), 7 of 116 on
  rc9, 0 of 118 with this change (median per-user speed 57.4 -> 60.5 tok/s); after a restart, 28 of 28 answers identical
  to before it. After a crash (not a clean stop) the index can miss the saves of its last write: those conversations are
  read again from the start (never from another one's state), and their files stay in the folder until the size cap
  removes them.
  - A write of the index that fails (a full disk, an I/O error, a quota) is no longer taken for a success: the last
    whole index stays, the failure is logged (`index write failed (<step> <file>: <reason>)`, the first of a run of
    failures, then at most once a minute, and `index written again` when a write works), counted in `/metrics`
    `xenithium:kv_spill_index_write_failures_total`, and a failed write at shutdown says so instead of nothing. Host
    gates: a missing folder, a temporary name that cannot be opened and a write that fails mid-file
    (`kv-spill-async-host`); an engine that cannot write its index keeps answering and counts it (`spill-reload-host`).
  - At a clean stop (SIGTERM) the final index, with the conversations the stop has just written from the cards, is
    written on the stopping thread after the scheduler has ended, with no time cap, as rc9 did; a write still in flight
    on the index thread is older and is never renamed over it (`index written at shutdown in N s` when it took a second
    or more). A first version of this change gave that write 8 s and then kept the older index, so those conversations
    would not have been found after the restart under a busy disk. Host gates: a final write that takes 8.5 s is written
    (`kv-spill-async-host`; `spill-reload-host`: index.bin then holds the conversations the stop wrote), and an older
    write in flight does not land over the final one.
- **WSL2 mode** (new [docs/wsl.md](docs/wsl.md); credit: a Reddit r/IntelArc user's WSL2 report, an Arc Pro B60 24 GB
  under Windows 11 + WSL2 + Docker, Level Zero through `/dev/dxg`, no xe driver). Detected when `/dev/dxg` exists and the
  kernel is Microsoft's or no `xe` driver is loaded (`util/wsl.hpp`); `XEN_WSL` / `--wsl auto|on|off` overrides.
  - Engine: sysman reads no free VRAM under WSL2, so the hot-expert count had to be set by hand (10,240 of 10,240 ended in
    `DEVICE_LOST`). `l0::vram_state` now gives an estimate there: Level Zero's total for the card (cut to the card
    table's figure if the driver counts shared memory), less the device memory this process allocated (counted in
    `l0::Context::alloc` / `free`, new `l0::device_bytes_in_use`), less `XEN_WSL_VRAM_MARGIN_GIB` (default 1.0). Every
    budget that read sysman (the auto hot-expert count, an auto KV pool, the qwen35 pool) works from it unchanged, with
    one log line per card saying what it budgeted from. Outside WSL2 mode the function returns what it did before. A
    test switch, `XEN_WSL_ESTIMATE=1` (with WSL2 mode on), uses the estimate even where sysman reads the card, so the
    two can be compared on a native Linux card.
  - `scripts/start-server.sh`: a context or KV pool you did not set yourself is capped at `XEN_WSL_CONTEXT_CAP`
    (131072; `off`) in WSL2 mode: the Qwen4 preset's 1M-token pool spilled into Windows' shared memory (20-44 tok/s
    instead of 270+). Your own `XEN_CONTEXT` / `XEN_KV_POOL_TOKENS` are kept. It passes `--wsl on|off` when it decided.
  - Server: an idle keep-alive (`--wsl-keepalive-s` / `XEN_WSL_KEEPALIVE_S`; 30 s in WSL2 mode, off elsewhere): with
    nothing running, waiting or being read, it submits one greedy 1-token request of a fixed prompt to the engine (no
    client sees it), so Windows does not page the idle card's memory out (the report: `!!!!!` replies after ~4 minutes
    idle; a 1-token request every 45 s prevented it). Its answer is compared with the first one; a different token is a
    loud WARNING and `xenithium:idle_keepalive_mismatches_total` (beside `xenithium:idle_keepalive_total` and `xenithium:idle_keepalive_failures_total`).
  - Server, every mode: a reply of one punctuation token 32 or more times in a row logs a WARNING and counts in
    `xenithium:garbage_replies_total`.
  - Docker: `compose.wsl.yaml` (the container gets `/dev/dxg` instead of `/dev/dri`, `/usr/lib/wsl` read-only and
    `XEN_WSL=1`; needs Compose 2.24.4+ for `!override`), added by `scripts/docker.sh` by itself when `/dev/dxg` is there
    and `/dev/dri` is not (`XEN_COMPOSE_WSL` forces it); `docker/entrypoint.sh` puts `/usr/lib/wsl/lib` on the library
    path when `/dev/dxg` exists. `scripts/install.sh` stops under WSL2 with a pointer to the Docker route.
  - Not tested on Windows by us (no Arc card there); docs/wsl.md lists what to test.
- **Installer: which model, and how fast** (`scripts/bline-recommend.py`, `scripts/data/expected-speed.json`). Step 1
  shows, after the cards and RAM are found, the models this installer can set up (Qwen4-35B-A3B 4-bit and 8-bit on 1 / 2
  cards per copy, Qwen3.8-Flash-Next on 1 / 2 / 4) with: whether each fits (the installer's own VRAM and RAM rules), the
  measured speed for exactly these cards (B70: 439-443 / 322-334 tok/s for one user on 2 / 1 cards; B65 and B60 from the
  testers' reports), who measured it and where it is written, and the other shipped presets (Flint, Qwen3.8-27B, Swift)
  with their documented figures. A combination nobody measured reads "not measured" (mixed card types: "not measured
  (mixed cards)"); no number is scaled or estimated, and a test re-finds every number in the document it cites. The
  default is the fitting row with the highest measured one-user speed, which on every layout is what the installer
  installed before; on a terminal (a real run, no `--yes`, no `--model` / `--bits` / `--copies-of`) it asks, and Enter
  takes the default. `--model`, `--bits` and `--copies-of` still decide when given.
- **Web page: a Benchmark tab.** It runs `xenithium-bench run --suite quick` against the page's own port (the launcher's
  Bench tab command; about 3 minutes) and shows the headline table (decode, the mixes, 1 / 4 / 8 users, prompt reads,
  decode at 32K, quality, tokens per joule). New `GET` / `POST /ui/api/bench` on the router and the single-copy UI:
  behind the key, the same security headers, and the browser can only send `{"action": "start"}` or `{"action":
  "stop"}` (one run at a time; nothing about the suite, URL or flags comes from the page). The key goes to the benchmark
  as `XEN_BENCH_API_KEY` in its environment, never on its command line, and is cut out of the log lines shown; the
  results are whitelisted to the headline numbers (no notes, no paths). `--bench-bin` / `--bench-runs` on both scripts.
- **Metrics tab: latency, prefill, cache and drafter charts, a last-hour view, CSV / JSON download.** The server's `/metrics`
  gains `vllm:inter_token_latency_seconds`, `vllm:request_time_per_output_token_seconds`, `vllm:request_prompt_tokens`,
  `vllm:request_generation_tokens` and `vllm:request_success_total{finished_reason}` (vLLM's names; the TTFT, end-to-end,
  queue and prefill histograms keep their names and now use vLLM's bucket layouts plus finer bounds; one clock read and
  one bucket add per request per step, 10 ns each in a host micro-benchmark). The tab charts p50 / p90 / p99 of the first
  token, the inter-token gap, end-to-end and queue time, prompt and output lengths (from histogram deltas), prefill next to
  decode speed (prefill as a trailing 30 s average), prefix-cache hit rate, drafter acceptance, requests started and ended per second by reason (trailing 30 s rates; 60 s in the hour view) and card temperature; "Last hour"
  keeps 360 readings of 10 s in bounded memory; the readings on screen download as CSV or JSON.
- **Web page: a Metrics tab.** Live charts of the last 10 minutes, a reading every 2 s: decode speed (all requests, per
  request), requests running / waiting, KV cache use, engine steps per second, tokens per step with the drafter, each
  card's power and busy share, and the Tier-2 spill saves / restores / index moves and preemptions as counters, with
  tiles for the current values and a table view under each chart (plain SVG drawn by the page, no library; one y-axis
  per chart, colours checked for colour blindness, light and dark). New `GET /ui/api/metrics` on the router and the
  single-copy UI: behind the key, the same headers, read-only, a fixed ring of 300 readings (`?since=N` for the newer
  ones). It reads the copies' `/metrics` and the cards' xe sysfs (energy, `gtidle` idle counter, `act_freq`; no root)
  and the VRAM this user's programs hold (DRM fdinfo) only while someone reads it: one sampler thread, started by a
  read, ending 30 s after the last one; with nobody watching nothing runs (host test: no scrape, no thread; while
  watched, 1-3 ms of router CPU per reading with two stand-in copies and two cards). The page asks only while the tab
  is shown and visible.
  `--metrics-interval`, `--metrics-idle`, `--procfs` on both scripts. `test-ui.py` gets a `metrics` section.
- **One 24 GB card**: presets `qwen4-35b-a3b-24gb` (text) and `qwen4-35b-a3b-24gb-vision` for one Arc Pro B60: 128K
  context and KV pool, 4 slots, `XEN_RESERVE=1.6`, the recorded hot-expert ranking, and a hot-expert ceiling of 9,500
  (vision off) / 8,500 (vision on), from the community reports (issue #6: the engine kept 9,051-9,182 on a native B60 at a
  262K pool; the WSL2 report: 9,500 worked at 128K, 10,240 = `DEVICE_LOST`, 8,500 safe with vision). Named only
  (`XEN_PRESET_EXPLICIT`): `PRESET=qwen4-35b-a3b-24gb scripts/b70/serve-1card.sh` (new `PRESET` there: the preset's slots,
  pool, vision and reserve become that script's defaults). The B65 is a 32 GB card and keeps the normal settings.
- **Docs: the optional DBlaze-FT drafter** (no engine, script or preset change). DBlaze-FT-Qwen4-35B-A3B is our retrain
  of RadixArk's Qwen4-35B-A3B-Dflash2 on Qwen4 models' answers to NVIDIA's public prompts (Nemotron-Agentic-v1,
  Nemotron-Post-Training-Dataset-v2; CC BY 4.0 on every row). Weights on Hugging Face
  (nxtlvltech/DBlaze-FT-Qwen4-35B-A3B, revision `e51eddfd`), none here. A drop-in drafter folder (`DRAFTER=` /
  `XEN_DRAFTER_MODEL`, with `--drafter-feat-tap 1`, which the serve scripts already pass); RadixArk's drafter stays the
  default. On 2 x Arc Pro B70 with ThinkingCap int4 (rc8 plus the Tier-2 reload fix), one user: agent conversations
  314.5 to 360.7 tok/s (+14.7 %), tool calls 335 to 392 (+17.0 %), short thinking-off replies +6.1 %, mixed thinking-on
  +3.9 %, thinking-off code and maths +1.4 %; chat, code, maths and prose with thinking on and the temperature-1.0 bench
  flat; on stock Qwen4 and Swift agent work +11.3 % and +8.2 %. Re-measured on rc9 with the speed charts' method (1 and
  2 cards, mostly thinking-off chat, code and maths): -0.9 % to +3.3 %, within noise (a -3.3 % 16-user row was CPU
  contention: alone, 1,075 vs 1,078 tok/s). All replies identical. Other engines load it as-is but need the same feature
  tap for this speed-up. Pages: `README.md`, `docs/drafting.md` (new section with the tables), `docs/qwen4-35b-a3b.md`,
  `docs/b70-cookbook.md` (step 4, comparison table, credits).
- Tests: new host gate `wsl-host` (detection over fake trees, the estimate and its cap, `--wsl` / `--wsl-keepalive-s` and
  their env, the keep-alive end to end over a scripted engine: off by default, sent only when idle, never while a
  request runs, the mismatch counted; the garbage guard); new host suites `tests/install/test-wsl.py` (start-server's
  WSL2 caps and overrides, the presets through `serve-1card.sh`, the Docker files) and
  `tests/install/test-recommend.py` (the speed rows and their cites, the table on typical machines, the defaults);
  `test-ui.py` gets a `bench` section (the route's key rules, start / stop / status, one at a time, the key never shown,
  the whitelist, a failing and a stopped run, the single-copy UI, `--no-ui`) and the auditor allows the sixth fetch root
  `END_BENCH`; `test-install.sh` checks the table, a pick of another row (8-bit, Qwen3.8), a bad pick, flags deciding,
  and the WSL2 stop.
- **Tests: `xenithium-test-moe` no longer fails on a rounding tie in the expert choice** (it reported 3 failures on the Qwen4 sizes): the prefill and decode paths add up the router scores in a different order, so a score sitting exactly on a bf16 rounding step can round either way and move one expert's weight by about 1.6 %. The test now compares the router scores of both paths (they must agree to 2^-12) and accepts a differing row only when each path's choice follows from its own scores; every such row is printed. A new CPU-only gate, `route-flip-host`, shows the effect. Test code only; the engine is unchanged. On two cards: 1899 checks pass, 0 fail, 1 accepted flip (score gap 8.1e-07 against a limit of 2.4e-04).
- **Tests: `test-update-core` is deterministic** (it failed in about 3 of 12 runs): its fake repositories now get fixed commit dates, and the "non-TTY without --yes refused, tree unchanged" check compares the head of its own repository instead of another fake repository's. 20 of 20 runs pass.
- **Tests: the `bench` host gate no longer fails in a container whose account is not the home folder's owner** (issue
  #6, reported by ufaf0052: 48 of 49 host gates in their Docker build, `HOME=/home/<them>`, the tests most likely run as
  another account such as root). Its "home path inside another path" case passed only when the login name equalled the
  home folder's name (the login-name mask then hid the path). The check now compares with what the two rules give for
  that path, whatever the names, and two new cases run the page in fresh processes with `HOME` set to a folder named as
  the login name and to one that is not. The report page itself is unchanged.
- **Docs: community rows** in `docs/b70-cookbook.md` (issue #6, ufaf0052): rc9 against `326ce187` on one Arc Pro B60
  with spill off, their label "1× B60, Gen3 x8, DDR3 host, pre-d22d73d8 checkpoint, spill off": the same speed within
  the launch-to-launch spread, and the 32K cold first-token gap seen on rc2 and rc7.1 with spill on is not there with
  spill off.

## rc9 (Dec 2026, Eastern, unreleased): Tier-2 reload fix (a session could be restored from another one's saved state), spill index across restarts, media input fixes

With KV spill off and no image or video input, rc9 gives the same answers as rc8. With spill on, a reload from disk now
always continues the conversation's own saved state.

- Engine, fix: a Tier-2 (disk) reload restores the record it chose, never the next one in the index. `place()` chose a
  saved record by its place in the spill index and reloaded it only after evicting the parked sequences it needed room
  from. Each eviction saves a record first, and once the index holds `--kv-spill-records` records (default 64) every
  save drops the least recently used one, which moves the records behind it down one place: the reload then took the
  record after the chosen one, another conversation's state. When that state's position was inside the new prompt, the
  request was answered over the other conversation's context, silently (another user's context on a shared server).
  When it was past the end of the prompt, the request never finished its prefill: every loop it read past its prompt,
  everyone else ran at about a quarter of their speed while its KV grew towards 1M positions, and it ended in `the
  prompt outgrew the KV capacity` (the server exited on rc7.1 and older; rc8 reran it from token 0, counted as a
  preemption) or a SIGSEGV in `Model::pf_start`. Present since the Tier-2 tier came in (the first B-Line commit, 4 Dec
  2026: every tag from rc2 to rc8 and the Qwen3.8 preview) whenever spill is on (`--kv-spill-dir`, `XEN_KV_SPILL_DIR`,
  or the installer's copies, which turn it on by default) and the record bound is above 0. Now every index record has a
  stable id; the reload finds the chosen record by id (it is kept from being the one dropped meanwhile), checks that it
  continues the prompt, and otherwise takes another record that does, or the cold prefill. New counter
  `xenithium:kv_spill_index_moved_total` and one log line (`moved in the index`) per reload whose record had moved.
  Host gate `spill-reload-host` (the shift with the wrong record inside and past the prompt, and a soak with
  preemptions; unfixed it gives a wrong answer and, under AddressSanitizer, the read past the prompt in the production
  stack).
- The Tier-2 spill index survives a restart (PR #17, bodogfoo; issue #15): it is kept in `<spill dir>/index.bin`
  (CRC-checked, written to a temporary file with mode 0600, `fsync`ed and renamed after every save) and read at start;
  records whose files are gone are dropped; a different model, bake, KV format, card count, drafter or spill layout
  drops the index and deletes the old records. On a clean stop the conversations parked on the cards are written first,
  for at most 20 s. The `xenithium:kv_spill_bytes` gauge is right from the start (deriknel). Developers: bump
  `KvSpill::kLayoutVersion` on any change of the KV or snapshot layout on disk, so an older `index.bin` is dropped.
- Media input (PR #8, Archmonger; field testing by deriknel):
  - Images in formats other than PNG and JPEG (WebP, GIF, BMP, TIFF, ...) are decoded through ffmpeg when it is
    installed (`--vision-ffmpeg`): a probe reads the size first (an image over the pixel cap is refused before
    decoding), the demuxer is chosen from the file's bytes and only the `file` protocol is allowed, with a 120 s and
    512 MiB bound. The 400 for an unreadable image says what the server takes and why the fallback refused it.
  - `input_text` and `output_text` content parts are accepted like `text`.
  - `GET /v1/models` lists `architecture.input_modalities` from the real media gate (`video` only when ffmpeg and
    ffprobe were found).
  - A request whose images or video need image rows held by running requests waits up to 10 s for them instead of
    getting 503 at once; a request never waits on rows it holds itself.
  - Request body cap: `--max-body-bytes N` / `XEN_MAX_BODY_BYTES` (default 64 MiB, `-1` = no cap, with a warning);
    the router's cap is `XEN_ROUTER_MAX_BODY` (default 256 MiB). The API key is checked before the body is read.
- Docs: `docs/server-env.md` "Tier-2 KV spill on disk" (the settings, restarts, the folder as user data, the reload by
  id); `docs/install.md`: the spill folder is safe to clear while the copies are stopped (it said at any time);
  `docs/troubleshooting.md`: the symptoms of the reload bug, the check and the stopgap; `SECURITY.md`: "Fixed issues".
- The prebuilt engine pin stays `PLACEHOLDER` (rc9 changes the engine again): installs and updates compile.

## rc8 (Dec 2026, Eastern, unreleased): the oversized-prefill crash fix, issue #6 follow-ups, background spill saves by default

With KV spill off (the default of the serve scripts) and no request hitting the new error path, rc8 gives the same
answers as rc7.1.

- Engine: a prefill call that the model refuses because the slot's KV would pass its capacity no longer ends the
  server. Before, the exception left the engine thread and the process exited (`server: qwen38 model: the prompt
  outgrew the KV capacity`), taking every running request with it. Now only that request is handled: when its prompt
  fits a slot it runs again from token 0 with the prefix cache off for it; when it cannot fit it fails alone with
  HTTP 400 naming the capacity and the prompt's tokens (an SSE error event for a stream). The admission refusal says
  the counts too and carries 400. New `/metrics` counters `xenithium:kv_state_retries_total` and
  `xenithium:kv_capacity_errors_total`. Host gate `kv-outgrew-host`.
- `scripts/install-deps.sh`: a run that stops before the packages are installed (Ctrl-C, a failed fetch, a failed apt call) removes
  what it added (the PPA / oneAPI source list and keyring, the priority-1001 pin file; an earlier pin file is put back). Once the install call has
  finished they stay. (issue #6)
- `scripts/bline-ctl.sh`: `stop --restore-clocks` and `restore-clocks` put the card minimum clocks and PCIe policy back to what
  the installer saved (sudo). A plain `stop` (also restart, the systemd unit) leaves them raised and says so. (issue #6)
- Tier-2 KV spill saves run on the background writer by default wherever spill is on: `scripts/b70/serve-1card.sh`,
  `serve-2card.sh` and `serve-smallcard.sh` set `XEN_SPILL_BATCH=1`, `XEN_SPILL_ASYNC=1` and `XEN_SPILL_STAGE_MIB=2048`
  when `--kv-spill-dir` (or `XEN_KV_SPILL_DIR`) is given, and `bline-ctl.sh` does the same for its copies (issue #6);
  `serve-qwen38.sh` already turned the writer on. These are our production values; measured on 2 x B70: the time one
  save held the scheduler 930 -> 170 ms on average. `XEN_SPILL_ASYNC=0` is the old synchronous save. The settings are
  now in `docs/server-env.md` and in the launcher (`xenithium-launch`, Diagnostics).
- The prebuilt engine pin (`scripts/data/engine-release.json`) is `PLACEHOLDER` again: it named the engine built from
  `bline-rc7`, which does not have the crash fix above, so an rc8 install or `bline-ctl.sh update` on a matching machine
  would have downloaded the old engine. Until an engine built from rc8 is published and pinned, step 3 and the update
  compile. The rc7 pin is kept as a test fixture (`tests/install/engine-release-rc7.json`) for the real-pin checks.
- `scripts/install.sh --host 0.0.0.0` with a single copy: the copy now listens on 0.0.0.0. Before, it was given the
  health-check address (127.0.0.1), so the option did not open a single copy to the network (copies behind a router
  were not affected: the router listens on `--host`). Health checks still go to 127.0.0.1.
- Docs: "Reach the API from another computer" in `docs/install.md` (the layout file's `host=` / `copy_host=` lines win
  over the script defaults) and a pointer in `docs/troubleshooting.md`; the one-card 8-bit numbers measured on rc7.1
  (10 Dec 2026: 152 tok/s for 1 user, 186 for 4 users, 171 for 16; 4,638 experts on the card) in README,
  `docs/qwen4-quant.md`, `docs/install.md`, `docs/SMALLCARD.md`, the installer's messages and the model catalog.

## rc7 (Dec 2026, Eastern, unreleased): prebuilt engine path, native downloader with import-local, community rows

Nothing below changes what the server answers. Defaults: step 3 uses the prebuilt engine when the pin matches your machine (`rc7-pin`: the engine built from the tag `bline-rc7`, asset `bline-engine-v0.7.0-rc7-linux-x86_64-bmg-neo26.44.tar.gz`, sha256 `71d8f9c7ada9be7f8659c7226a4a5933d7d3e5a6a6e1046043cff023c4c9d3f2`) and compiles otherwise; the model download is still the Hugging Face tool.

New:

- Prebuilt engine (`docs/install.md` "Prebuilt engine", `docs/releasing.md`): a reproducible packer (`scripts/b70/build-release.sh`: fixed modes and umask, `SOURCE_DATE_EPOCH`, files list equal to the manifest, a dry run that builds nothing; `dist/` is git-ignored), a pinned manifest (`scripts/data/engine-release.json`) with 64-hex sha256 validation, and `scripts/bline-engine-fetch.py` (https only, size-capped, sanitised tarball name, safe extraction, sha256 of the tarball and of every file, atomic swap). `install.sh` step 3 uses the prebuilt engine when the pin matches this machine (NEO compute runtime and oneAPI versions, CPU, kernel, glibc, GPU), else compiles; `--build-from-source` forces the compile. `bline-update.py` already knew this path and now finds a working fetcher.
- `scripts/bline-fetch.py` and `scripts/data/mirrors.json`: downloads with progress and ETA, resume, mirror fallback, sha256 per file and git-LFS pointer refusal; `import-local` reuses model files already on disk with a mandatory size pre-filter before any hashing (a sizes list ships for the 4-bit model). `install.sh --downloader native`, `--import-dir DIR`, `--mirror NAME`, also passed on by `bline-ctl.sh models install`.
- Docs: the community results of issue #9 (HP Z6 G4, 2 x B70: rc2, rc3, rc4 on int8 and rc3 on int4, quality 100 % in 10 runs, needles at 32k / 128k / 250k, PCIe Gen3 x16) in the cookbook; `docs/fast-preset.md` now says the preset was measured safe for everyday questions on Qwen4 only and costs accuracy on Qwen3.8 (248 right against 263; math -12, everyday -3).
- Tests: `tests/install/test-prebuilt.py`, `tests/install/test-fetch.py` and two new sections of `test-install.sh`, all on fake servers on 127.0.0.1.

## rc6 (Dec 2026, Eastern): opt-in fast preset, install fixes, 32 GB and chipset-slot fixes, troubleshooting page

With the preset off (the default) rc6 gives the same answers as rc5 on the cards (smoke: greedy items and the thinking-budget cases identical). Nothing below is on unless said.

New:

- Opt-in "fast" preset: `"preset": "fast"` on a chat request, or `XEN_PRESET_DEFAULT=fast` / `--preset-default fast` for the server. It halves the thinking budget in force and puts a short voice text in front. Never on a tool turn, never over a request's own system or developer message (unless the request sends `"preset_with_system": true`). Off by default. Measured numbers and the math loss are in `docs/fast-preset.md`. The voice text is the `/caveman` skill of Julius Brussee (Apache-2.0; NOTICE).
- `docs/troubleshooting.md`, linked from the README and `docs/install.md`.
- Community results for issue #6 (B60 24 GB, 2x B70) and issue #11 (2x B65, 32 GB desktop) in the cookbook, credited to the testers.

Fixes:

- `install-deps.sh` keeps a newer installed GPU runtime instead of pinning it down to the lock; fetching locked packages is bounded (`XEN_DEPS_FETCH_BUDGET`, default 120 s) and then names Intel's apt route; `--allow-downgrade` (`XEN_DEPS_DOWNGRADE=1`) replaces it on purpose (ufaf0052, #6).
- `install.sh`: the optional ASPM and clock steps say what they need when the write is refused (ufaf0052, #6). The low-RAM choice now comes before the RAM check, and a failing RAM check in `--dry-run` is a warning (dzbodula, #11).
- `check-pcie-topo.py`: a chipset-attached card gets no peer recommendation, with what to try instead (deriknel, #12). Docs explain the x1 reading in `lspci`.
- Host-staged two-card mode (`XEN_P2P_MODE=host` with `XEN_PF_SEL_OWNER_TP2=1`): the selection flag lines were built for four cards only, so the first long prompt on two cards threw. Fixed, host-tested, not yet run on two cards (deriknel, #12).
- A peer mailbox that cannot be made resident now names the two cards and their link and says what to try (deriknel, #12).
- Server start-up names a missing drafter folder, a missing `config.json`, or a config with no block drafter (deriknel, PR #13).

## rc5 (9 Dec 2026, Eastern): web chat page, model picker, safe updates, low-RAM and kernel guards

On the cards rc5 gives the same answers as rc4 (card smoke: 20 of 20 greedy answers identical, thinking-budget cases identical).

New:

- Web chat and status page at `/ui` (localhost; the router serves it with several copies, `scripts/bline-ui.py` with one; `--ui-port`, `--no-ui`): key gate, streaming chat with a collapsible thinking block, per-copy status, copyable setup snippets.
- Model picker with a fit check: `scripts/bline-ctl.sh models list|info|install` and a Models tab in the web page; 9-entry catalog checked against the README and docs (`check-catalog`). A 24 GB Arc Pro B60 is offered Qwen4 int4 (int8 still needs 32 GB per card).
- Safe updates: `scripts/bline-ctl.sh update` (stage, smoke test, swap, roll back on any failure after the swap; `--check`, `--dry-run`, `--from-tarball`), `check-settings` and `reset-settings` (backs up first).

Fixes and checks:

- Kernel guard for `XEN_UNCOMPRESSED=all` on Linux older than 7.2: the engine, `scripts/start-server.sh` and the installer warn and use `peer` (override `XEN_UNCOMPRESSED_ALL_OLD_KERNEL=1`). Finding and fix by bodogfoo (commit `ced688b`, issue #15); host test `kernel-guard-host`.
- Installer picks the low-RAM settings (`XEN_PLE_RESIDENT=0`, `XEN_PREFIX_CACHE_GIB=3`) on a host under 40 GiB of RAM, prints what it chose, `--low-ram auto|on|off`. From dzbodula (#11) and deriknel (#12).
- Docs: "Building from source" (`--build-from-source`, the container route, `install-deps.sh` warning, the `reasoning` field and `max_tokens`) for ufaf0052's B60 report (#6); the low-RAM note now says the installer does it.
- PCIe link check in `check-pcie-topo.py` (slot width of x16 cards, chipset-attached cards), run by `start-server.sh` as a warning only (`XEN_TOPO_CHECK=0` to skip). Prompted by the r/IntelArcPro 2x B70 x8/x8 report and deriknel (#12).
- Router: the copy's slot is given back before the client gets the last bytes of an answer (the "40 requests at once" test flaked because a fast client could still see the slot in use).
- rc4 host-test fixes: `launch` (XEN_W8_ONE_CARD in the launcher schema, as proposed by Archmonger in #8; the two ranking checks no longer depend on a built server) and `thinking-budget-host` (the close's room counts the block's end token; no drafts after the engine's close; two stale checks).
- Thinking budget: the close's room counts the block's end token and no drafts are built on the engine's close; output unchanged (card smoke identical to rc4).
- Launcher schema: `launch` test fixes as above; the router and install tests now use their own free ports.

## rc4 (8 Dec 2026, Eastern): picks from upstream Xenithium v0.1.0, tool-call fixes, small cards

Picked from Niluthon's Xenithium `v0.1.0` (tag `b088533`) with `git cherry-pick -x`, original author and message kept; the
upstream commit is named in each message. Not picked: the web console and Docker, upstream's own Qwen4 port, 128-row steps,
the settings catalog (every catalog hunk was dropped or redone as an environment variable or flag).

- Decode kernels sized to the card's thread slots, with the launch profile they need (`--launch-profile auto|b70|b65|b60|b50`, `XEN_LAUNCH_PROFILE`) and the Arc Pro B50 card row: `7bbed59`, `57c7a69`, `9e15572`, `59eb354`, `5dc4621`.
  Same bits on a B70 by construction (a B70's profile is pinned by a compile-time check); the gain is on cards with fewer cores' slots, not on a B70.
- Chat parser: `854dd06`, a tool call inside the thinking block ends the reasoning when the request has tools.
- Robustness: row reader without readahead, retried reads and slow-gather logs (`2499685`), `--ple-dir` (`e7e98c5`, `eb54fe3`), SSE keep-alive comments while a
  stream is silent (`ca048f1`, `--sse-keepalive-ms`, default 5000, `0` = off; comment lines only), deep-lookup crash fix (`6925105`).
- Off by default here (upstream has them on): the decode attention on the fa body for long chains and wide trees (`f5b7491`, `6a6109e`; B-Line `XEN_ATTN_DEC_FA=1`,
  re-implemented gates and test from `1587462` / `d5a3230`), deep lookup for copying requests (`4023042`; B-Line `XEN_LOOKUP_DEEP=1`).
- Qwen4 prefill attention on integer XMX (`5f0152f` ... `422129d`, 11 commits), off by default: `XEN_QSA_PF_XMX=1|2|3`. On our two-card test mode 2 read 3-5 % slower
  at 6K and 32K and its greedy text differs from the default (it is not bit-identical), so it stays off.
- Ours: `tool_choice: "none"` renders no tools on Qwen4 and Qwen3.8 and the server logs a warning when a dropped call leaves the reply empty (reported in nxtlvlyt/b-line issue #10);
  a `toolcall-set` host test; the Qwen4 and Qwen3.8 chat goldens run against upstream's checkpoint-encoder goldens (differences listed in the release notes);
  12 GB / 16 GB small-card presets with the DFlash 2 drafter, `scripts/install.sh --small-cards`, `XEN_VRAM_CAP_GIB` ([docs/SMALLCARD.md](docs/SMALLCARD.md)).

## Rebase onto upstream Xenithium `ab8e45b8` (3 Dec 2026) and Qwen4 wiring

Rebased the B-Line port onto Niluthon's Xenithium upstream `master` (`ab8e45b8`, 3 December 2026; 40 newer upstream
commits by Niluthon and upstream contributors):

- Upstream changes brought in from Niluthon's Xenithium:
  - Batched speculative-decode accept behind `XEN_ACCEPT_BATCH=1` (upstream PR #36, off by default).
  - Copy kernels for small device-to-device transfers ahead of compute kernels on Arc B60 / Level Zero v2 (upstream
    PR #33).
  - Prefix-cache policy switches `--pc-mark-last 0|1` and `--pc-slot-reserve 0|1` (now on by default),
    `XEN_PC_FORK_UNSHARED`, `XEN_PC_LCP_LOG`, resident-snapshot abort/short-prompt fixes (upstream PR #34), and
    `prefix_live` continuing short follow-up turns.
  - `qwen38` MTP prompt pass copying next tokens from pinned `next_host`.
  - Qwen3 near-miss tool-call recovery and `XEN_TOOL_PARSE_LOG` (upstream PR #40; also applies to Qwen4).
  - Quoted image placeholders read as text next to real images, over-long prompt context-length errors (upstream
    PR #31), images with trained QSA and ViT device `attn_scale` (upstream PR #22), `prefix35` repeat/layer-hash probe
    modes (upstream PR #35), and the upstream README / moved recommended-settings docs refresh.
- Our Qwen4 / `qwen38` wiring on top of the rebase:
  - `XEN_ACCEPT_BATCH=1` (off by default, same switch as upstream `qwen35`) now also batches Qwen4 / `qwen38` draft-tree
    accepts per card: new `qsa_kv_move_many` (all QSA layers and up to 16 segments per launch) and `ple_move_many` (PLE
    conv-ring moves), with byte-exact GPU tests in `tests/test_qsa.cpp` and `tests/test_ple.cpp` and updated docs /
    launcher schema (`docs/server-env.md`, `tools/launch/settings.cpp`).
  - Copy kernels for small D2D head/MTP handoffs in `src/arch/qwen38/{prefill,drafter}.cpp` and
    `DFlash::save_step_features` in `src/arch/common/dflash.cpp` (ahead of `final_mix`, `hc_mixer`, `mtp_pass`, and
    `df_rows_gather`, matching upstream PR #33 for Arc B60 / Level Zero v2).
  - `placeholder_literals` clears `ChatOptions::spans` on its equality re-render so Qwen4's caller spans are never
    mutated.
  - Updated `scripts/install.sh` pre-baked format ancestry checks (`BAKED_MIN_COMMIT` / `BAKED8_MIN_COMMIT`) to the
    rebased commits `ca440bc` and `0b52ab5` (formerly `8c9e28b` and `7cf0ed9`).

## Stability, readiness, and tester feedback fixes (6 Dec 2026)

rc2 (branch bline-rc2), on top of the above: issue #9 bind default 127.0.0.1 and refusal of a non-loopback bind without a key
(`--allow-insecure-bind`), ffmpeg input format and protocol whitelist for video; qwen38 prefix snapshot copy chain ordered with queue
waits (`XEN_SNAP_NOSYNC=1` opts out); installer: Arc Pro B60 warning and 24 GB preset seeded into copies.env (issue #6);
moe_rows near-tie tolerance in tests/test_moe.cpp (test only); DFlash2 licence wording (Apache-2.0). See RELEASE-NOTES-rc2.md.

Fixes prompted by tester reports (issues #4, #5, and community feedback; all engine defaults unchanged unless noted):

- Small-card presets now run the DFlash 2 drafter (they had it off, so 1.01 tokens per step); launcher passes `--drafter-feat-tap 1`, `NODRAFT=1` opts out.
- Small cards, experimental, off by default (branch `bline-smallcard`; the idea is Xe Serve's, Apache-2.0): `XEN_VRAM_CAP_GIB`
  (every budget sees at most that much VRAM per card: sysman size and free memory, `Device::budget_vram`, `--plan`; refused
  at start when not 4-1024), presets `qwen4-35b-a3b-small12` / `-small16` (opt-in by name), `scripts/b70/serve-smallcard.sh`,
  `install.sh --small-cards` (B580 / Pro B50 by PCI id, one card per copy), `scripts/smallcard-budget.py`,
  `docs/SMALLCARD.md` (budget, speed estimate, how to test on a capped B70). Host tests only; no GPU run yet.
- Readiness gate (issue #5): `/health` and `/ping` return HTTP `503` (`Retry-After: 1`) until prefix-cache host buffer
  pre-pinning (`snap_prepin`), `warm_up()`, and post-warm-up setup (bucket graphs / `kv_fit`) all complete, guarded by a
  single atomic `ready_bits_` bitmask in `BatchEngine` (fail-closed on warm-up error).
- Resident PLE `mlock()` (issue #5): `RowReader::make_resident()` calls `::mlock()` so heavy page-cache churn cannot
  swap out the ~20 GiB PLE table, with a non-fatal fallback and clear warning if `RLIMIT_MEMLOCK` is too low; serve
  scripts raise `ulimit -l`, `bline-ctl.sh unit` sets `LimitMEMLOCK=infinity`, and `install.sh` warns when the hard
  limit is below 24 GiB.
- Prefix-cache snapshot eviction & host/device UAF fixes (issue #5):
  - `qwen38` and `qwen35` snapshot save/restore/eviction/teardown and Tier-2 spill reload wait on per-card copy events
    before reusing or unpinning `r.host[c]`, and drain GPU queues before any lazy `alloc_host()`.
  - `qwen38::Model::prefill_abort()` drains compute and side queues (per-queue `try/catch`) before dropping `pf_run_`;
    `pf_start()` waits on its small pageable metadata copies; `qwen38` MTP passes track per-buffer copy events
    (`seg_ev`, `ids_ev`, `next_ev`); `Head::Head()` waits on its TP>1 `empty` copy; `logprob_stats`, `pf_head_rows`,
    `snap_fork`, `kv_copy_pairs`, `qwen35::pf_step`, and `VisionTower::encode` hoist `int64_t` bounds checks and add
    no-throw unwind drain guards; `embed_gather`/`embed_gather_ext` require explicit positive `vocab`/`extra_rows` and
    clamp out-of-range IDs; `BatchEngine::pc_tier2_in()` fixes a missing `++pc_count_` update.
- `kv-lend` × `expert-exchange` synchronization and startup/warm-up hardening (issue #5):
  - Cross-engine `ccs`/`bcs` fences around expert exchange Stage 1/Stage 2 and `lend_raise`/`lend_idle`, 4 KiB
    `KvLend` alignment, 256-blob `lend_copy` chunking, and skipping `xpl_->round()` during warm-up (`!learn_`).
  - Behind existing flags (behaviour unchanged when `kv-lend=off`): uncompressed KV pool BOs when `opt_.kv_lend` is on
    (`Fabric::alloc_uncompressed()`), DFlash VRAM headroom budgeting with eager fallback on graph finalize failure, and
    higher graph headroom floors only when `kv_lend_on()`.
  - Resident and warm-up PLE rows pre-publish before `run_graph`/`submit_step` (no GPU spin-wait), NVMe spin-wait
    budget tightened to `[200M, 1.0B]` cycles, device USM alloc/free hardened in `pf_dense`, `onednn_pf`, and
    `w4a16_rows`, a 32-token priming wave prepended to `serve::warm_plan()`, and large warm-up prefills split into up to
    4 layer parts. New 1-card GPU gate suite: `scripts/b70/gate-lend-uaf.sh`.
- Top-level `enable_thinking` (tester feedback): `/v1/chat/completions` and `/v1/responses` accept top-level boolean
  `"enable_thinking"` (non-bool returns HTTP `400`; explicit `chat_template_kwargs.enable_thinking` still wins).
- Arc Pro B60 (24 GB) installer support & docs (issue #4 and tester feedback): `scripts/install.sh` accepts 24 GB B60
  cards (`0xe211`) alongside B70/B65 with VRAM notes and fake-machine tests; `docker/Dockerfile` keeps a hard `ctest`
  gate on all host tests except the two known failures (`thinking-budget-host`, `launch`); docs add the Ubuntu 24.04
  Docker route, `XEN_SERVED_NAME` gateway-sharing tip, and 45 GB pre-baked download note.

## Qwen4-35B-A3B (`model_type qwen4_moe`)

Served by the existing `qwen38` arch module (the same graph as Qwen3.8 Flash-Next at smaller sizes); every size is read
from `config.json`. Details and the bring-up order: `docs/qwen4-35b-a3b.md`.

- Arch gate: `qwen4_moe` / `Qwen4Moe*` accepted (`src/arch/qwen38/arch.cpp`, `src/text/chat_registry.cpp`).
- Attention: a group-8 QSA kernel instance (16 q / 2 kv heads) for one or two cards; other head shapes are refused at
  load with a message (`qsa_heads_built`).
- Hyper-connections: the register norm for hidden 2048.
- Chat format: a built-in Qwen4 renderer (`src/text/chat/template_qwen4.cpp`) that matches the official template byte
  for byte (effort turn, compact thinking, tool turns, `preserve_thinking`), effort aliases (none/false/0/disabled = off,
  minimal = low, medium = high, max/ultra = xhigh), and `enable_thinking=false` wins over any effort.
- Tokenizer: reads `tokenizer-compat/tokenizer.json` when the root has none; keeps Qwen4's six markup tokens (`<think>`,
  `<tool_call>`, `<tool_response>` and their closers) when decoding with special tokens skipped, so reasoning and tool
  calls are parsed.
- Reference tokenization: a Qwen4 prompt is tokenized span by span like the model card's reference encoder
  (`encoding_qwen4.py`): template scaffold with control tokens, request text as plain text. Chat markup typed into a
  message (`<|im_end|>`, `<think>`, ...) stays text and can no longer become a control token. Also for Jinja templates
  that add system turns after the effort turn. `xenithium-render-tokens --flat` shows the old behaviour.
- `--effort-raise 0|1` / `XEN_EFFORT_RAISE` (default 0): `high` and an unset effort render as `xhigh`.
- Opt-in "fast" preset (`"preset": "fast"` in a chat request, or `--preset-default fast` / `XEN_PRESET_DEFAULT`, default off): half the thinking budget plus a short-voice system prefix; never on tool turns or with the request's own system prompt unless `preset_with_system`. Voice text from github.com/JuliusBrussee/caveman (Apache-2.0, NOTICE). See `docs/fast-preset.md`; gate `fast-preset-host`.
- Bake: `rtn`, `check-layout`, `synth` and `assemble --act-bits 16 --natives optional` take the expert shape and layer
  count from the source config; `assemble` copies `tokenizer-compat/`.
- PLE table: `XEN_PLE_RESIDENT=1` copies the int8-row table into host RAM at load (`RowReader::make_resident`).
- KV: `XEN_KV_FP4_QAT=1` (Qwen4 only, default off) applies the QAT NVFP4 round trip to K and V before the store, as the
  model was trained (the round trip only: the KV cache itself stays int8 / int8-v4; NVFP4 storage is a known gap). The auto KV pool counts each context at most 262,144 tokens before the experts.
- DFlash 2: a null `num_target_layers` and causal blocks (RadixArk's Qwen4 DFlash 2 drafter) load; `--drafter-feat-tap`
  and `--drafter-feat-shift` choose which layer's output feeds the drafter. `--drafter-feat-tap 1` (the input the next
  layer's attention reads) is the setting we serve with. The drafter, our changes around it, the numbers with it on and
  off, and its licence status: `docs/drafting.md`.
- Presets: `models/presets/qwen4-35b-a3b.env` and `.tp2.env`; `start-server.sh` and `make-hot-rank.sh` accept
  `qwen4_moe`.
- Reference check: `tools/qwen4_ref/qwen4_ref.py` (layer-truncated and whole-model comparisons against transformers).

## Weights and multi-card decode (qwen38)

- `--w4-tensors PAT,...` and `--w4-mse 0|1`: chosen dense matrices (the GDN projections) as int4 g128 at load.
- `--w4-rot 0|1` (default 0): those matrices in a block-Hadamard basis (H128 along k); their GEMMs rotate the input.
- `--decode-wire auto|bf16|fp32` (default auto = fp32): the decode step's two-card attention-side sums on a bf16 wire.
- `--rows32-from N` (with `--step-rows 32` or 64): the stream count from which a step takes the 32-row budget.
- `--decode-moe-wire auto|bf16|fp32` (default auto = fp32) / `XEN_MOE_WIRE_BF16=1`: the decode MoE combine's two-card
  sum on bf16 partials (a numerics change; exact host form in `kernels/moe/moe_wire_ref.hpp`).
- `XEN_HC_PAIR_NORM=1` (two cards): the decode GDN / QSA sum made inside the next mixer's norm launch (same bits, fewer
  launches).
- Fabric: the mailboxes the other cards write into are allocated uncompressed (on recent kernels the runtime compresses
  peer-accessible device memory and peer stores read back wrong); `XEN_UNCOMPRESSED` = `peer` (default) / `all` / `none`.

## Thinking budgets and reasoning fields

- `--thinking-budget N` / `XEN_THINKING_BUDGET`: a forced close of the reasoning block after N tokens (0 = off, N < 0
  exits 2), `--thinking-end-str S`.
- `--thinking-budget-table "minimal=512,...,default=8192"` / `XEN_THINKING_BUDGET_TABLE`: per-effort budgets; a request's
  own `thinking_token_budget` wins. The OpenRouter-style `{"reasoning":{"effort":X}}` alias is read when
  `reasoning_effort` is not set; `"off"` and JSON `false` mean no thinking.
- The server hands the engine the open reasoning block for thinking chat requests (the budget is armed over HTTP).
- `scripts/b70/serve-1card.sh` / `serve-2card.sh` (6 Dec): `XEN_EFFORT_RAISE=1` and `XEN_THINKING_BUDGET=8192` by
  default (0 restores the official template / no cap). Engine defaults are unchanged.
- `xenithium-render-tokens`: a chat request -> the prompt text and token ids the server builds, offline (template parity
  checks).

## KV spill tier (NVMe / RAM)

- `--kv-spill-dir`, `--kv-spill-gib`, `--kv-spill-min-tokens`, `--kv-spill-records`: parked sessions are written to disk
  and restored on resume instead of a cold prefill (default off). Counters in the engine line and `/metrics`.
- Fixes: the restored state resumes at its position, failed records are dropped, the last snapshot is written before a
  slot is freed, a KV image is only committed with its snapshot.
- Batched copies (default; `XEN_SPILL_BATCH=0` = one page at a time, `XEN_SPILL_BOUNCE_MIB`, 64): a KV image as runs of
  consecutive pages through a large bounce, a slice-by-8 CRC (same value), and an optional background writer
  (`XEN_SPILL_ASYNC=1`, `XEN_SPILL_STAGE_MIB`) with separate data and commit threads, so a save no longer holds every
  user on the engine thread. Keys never repeat after a restart, a record and its snapshot are kept or evicted together,
  drops cancel pending writes, and every way out of a save releases its buffers.

## Prefill scheduling and images (qwen38)

- `--prefill-burst-min N` / `--prefill-burst-ms MS`: burst admission (many short prompts run back to back).
- `--prefill-group-ms MS`: a stall cap for merged calls.
- `XEN_QWEN38_PF_MERGE=1` (with `--prefill-merge N`, four cards): one prefill call for several sequences;
  `XEN_QWEN38_PF_FUSED=1`, `XEN_QWEN38_PF_FUSED_LANES`, `XEN_PF_FUSED_SCALE`: fused group lanes for merged calls.
- `XEN_QWEN38_MROPE` (with `--vision 1`): image rows use M-RoPE 3-D positions; the drafter prefill takes them too. On by
  default for Qwen4 (`qwen4_moe`, which was trained that way; `XEN_QWEN38_MROPE=0` turns it off), off for Qwen3.8 (`=1`).
- `XEN_GRAPH_FLOOR_GIB`, `XEN_GRAPH_ROOM_MIB`: VRAM headroom for decode graphs.

## Two-card prompt read (qwen38)

Environment switches read at load (`include/xenithium/arch/qwen38/pf_exact.hpp`), all off by default. They act on two
cards with expert TP only (one and four cards are unchanged) and keep every output bit: they move per-row work to one
card or skip work no card reads. `scripts/b70/serve-2card.sh` turns them on; `docs/b70-cookbook.md` step 6a has the
numbers.

- `XEN_PF_OWNER_TP2=1|2`: the four-card "rows by owner, in lanes" prompt path on two cards (each row's mixers, PLE and
  shared expert on one card, the sums left with it, lanes overlap the copies with work); 1 also shares the GDN input as
  int8 rows (W8A8-row trunk), 2 as bf16 rows. `XEN_PF_OWNER_TP2_LANES=1..4` caps the lanes, `XEN_PF_OWNER_TP2_MOE=1|2`
  sets the MoE calls per lane set.
- `XEN_PF_SEL_OWNER_TP2=1` and `XEN_PF_ROUTE_OWNER_TP2=1` (with `XEN_PF_OWNER_TP2`): the QSA indexer's select, and the
  MoE router and top-k (W4A16 prompt experts), on each row's own card, the picks shared.
- `XEN_PF_SHARED_OWN=1`: a split two-card call without lanes runs the shared expert on the card's own rows only.
- `XEN_PF_DFLASH_CTX=0..3`: the DFlash 2 drafter's context pass of a prompt's last call runs after the first token is
  picked (1), and a call longer than the drafter's ring runs it on the rows the ring keeps (2); 3 = both.
- The lane cut and lane count rules moved out of `Model::pf_start` unchanged; the load log prints the switches in effect.

## Server and diagnostics

- `--api-key-file FILE`: `/v1/*` needs `Authorization: Bearer <key>` (401 otherwise); the key is read from a file,
  never from the command line. `/health`, `/ping`, `/version`, `/metrics` stay open.
- `--model-alias A,B`: extra model names a request may send.
- `XEN_WARM_SWEEP=1`: one more warm-up wave so decode graphs of every row count are recorded at boot.
- `XEN_PF_LOG`: also logs speculative steps and graph recordings. `XEN_GRAPH_LOG=1`: graph recordings only.
- `XEN_STEP_TIMERS=1`: a speculative step's host timeline, printed every 512 steps. `XEN_VERIFY_FETCH=1`: a verify's
  readbacks are queued behind its step graph (same kernels and tokens, fewer host waits). Both off by default.
- `scripts/start-server.sh` and `scripts/make-hot-rank.sh`: the "containers hold the cards" check now counts only
  containers that can reach the cards (privileged, a `/dev/dri` device, a device cgroup rule for the DRM major or every
  major, an Intel CDI device, or a bind mount of `/dev` or `/dev/dri`; Docker and Podman) instead of every container;
  `XEN_OTHER_CONTAINERS_OK=1` skips it. The launcher's own check (`tools/launch`) is unchanged.
  The check is `xen_gpu_containers` in the new `scripts/container-check.sh`. `start-server.sh` also refuses an
  `XEN_UNCOMPRESSED` other than `peer`, `all` or `none` before launch (the engine does the same, later and less friendly).
- Structured output: a JSON schema's string `pattern` is supported instead of answering 400 (`src/text/json_regex.cpp`:
  the ECMA-262 subset without lookaround, backreferences or `\b`, compiled to a byte DFA over the decoded value; ^ / $
  only at the ends of top-level alternatives). It also applies to a `tool_choice` named / required tool's parameters,
  where agents such as omp put patterns. A schema the grammar cannot express under `tool_choice` now answers 400 with
  `param` `tool_choice` instead of `response_format`. Compiling is bounded: a pattern's DFA states keep only the NFA
  states with byte edges (and the end), the unanchored ends share one loop, a state that has matched with nothing
  required after it is one state, and a schema's patterns share a work budget (~0.4 s), with at most 128 different
  patterns of up to 4096 bytes (const / enum patterns count). The server compiles a schema outside its lock and caches
  refusals as it caches grammars. With `minLength` / `maxLength`, a patterned string only takes bytes that still leave
  a match of an allowed length; `\` and `\u` are offered only where an escape can continue (not mid-UTF-8, not after
  the last character a pattern takes). A `pattern` next to `anyOf` / `oneOf` / `allOf` applies to their string
  branches; next to `$ref`, or with a different pattern in a branch, it answers 400 (it is never ignored).
- `scripts/oneapi-env.sh`: a component-layout oneAPI with neither the umbrella folder nor `setvars.sh` is found through
  `compiler/2026.2*` / `compiler/latest` (and `dnnl/...`).

## 8-bit experts option (int8 rows, W8A16)

A second routed-expert format for Qwen4-35B-A3B: int8 with one symmetric fp32 scale per output row (the trunk's own
load-time rule, `quantize_i8_rows`), bf16 activations. Off unless you bake or download it (`scripts/install.sh --bits
8`); the live int4 build is unchanged. Details, CPU and card numbers: `docs/qwen4-quant.md` ("Q8 experts option").

- Bake: `xenithium-bake rtn --bits 8` (per expert `weight` I8 + `weight_scale` F32, file metadata
  `xenithium_expert_format w8r1`), `assemble --expert-bits 8` (the `quantization_config`: `bits 8`, `group_size -1`,
  `packing_format xenithium:w8-row`, `xenithium_expert_format w8r1`), `pack-native` (`native/experts-LNN.w8r1.tp2`),
  `check-layout --bits 8`; `scripts/b70/bake.sh` `BITS=8` (and `PLE=`, `THREADS=`).
- Loader: `Config::wfmt` (`ExpertFormat`) from the config with a format version check; `validate()`, the expert
  store and `pack-native` refuse a config that does not match the expert files (tensor names, file metadata), mixed
  bakes, a newer format, and `native/` packs of the other format. Blob layout `kernels/pack.hpp` `moe_w8_layout`
  (`pack_dense_i8` tiles + fp32 row scales; 1,583,104 bytes per expert per card at TP2), `moe_tp_layout` / `moe_split_tp`
  / `moe_tp_content` take the format.
- Kernels: `MoeShape::wfmt`; decode W8 bodies for gate_up / down (every row shape 1-32, row tiers, two- / four-block
  bodies, the verify and multi-stream steps; one fp32 chain per k part, the row scale once: `dense_gemm`'s int8 sums;
  gate_up k split 8 at every row shape, as int4, so a row's bits do not depend on its step's row count);
  prefill W8 blocks (`moe_rows_gate_up_w8_blk` / `moe_rows_down_w8_blk`, 256 GRF); the test helper `moe_swiglu_rows`.
  Refused with int8 experts: W4A8, rotation, the CPU expert path, 64-row steps, segment kernels.
- Server: `--decode-moe` / `--prefill-moe` take `w8a16` (on an int8 bake `auto` and `w4a16` mean it); one card refused
  unless `XEN_W8_ONE_CARD=1`; four cards, `--moe-cpu`, the MTP drafter refused. Presets `qwen4-35b-a3b-w8.env` /
  `.tp2.env`; `serve-2card.sh` takes an int8 bake (since 6 Dec, `serve-1card.sh` takes it too: see below).
- Tests: host `moe-w8-host` (new), `qwen4-host` and `quant-host` extended; GPU `moe` W8 sections (bit-exact against
  `dense_gemm` int8 and exact sums, prefill against decode). First card run (5 Dec): 468 checks passed, 14 failed;
  fixed since: the decode gate_up k split (16 at 1-8 rows, 8 at 16-32 broke "16 rows == 8 + 8"), the
  prefill y check (it read h back after a second call, whose list order can differ; now the first call's h, and the
  rerun is compared per assignment), and the h-vs-reference bound for W8 (elements past 4 ulps are held to the fp32
  summation error bound: near-cancelling g / u, see `tests/test_moe.cpp` `h_ok`). The bit-exact sections also run gate_up
  k split 8, the default now. Second run 608 / 0; the card KL probe still had int8 rows 1 vs rows 4 DIFFERENT (int4
  bit-identical): under the kernels' default fast floating point the compiler re-associated the swiglu `g x sigmoid(g)
  x u` per instance, and the W8 one-row bodies (1-row steps, the 1-row slot tier of 8- / 16- / 32-row steps) multiplied
  (g sigmoid(g)) u where every other instance had (g u) sigmoid(g) (IGC ISA): a bf16 h flipped about once in 10^5, so a
  row's bits depended on its step's rows. Fixed with one W8 swiglu, product order pinned (`src/kernels/moe/w8_swiglu.hpp`,
  reassociation off; decode gate_up, prefill W8 block, `moe_swiglu_rows`); int4 instances unchanged. New W8 gate:
  1- / 2-row steps against the same rows in 4- / 8- / 16- / 32-row steps, 16 inputs x 32 rows, one card and TP2 on both
  wires. Third run on the cards: 628 / 628, and the KL probe's rows 1 vs rows 4 bit-identical.

## Tools

- `xenithium-probe` / `xenithium-inspect`: TP2 half-expert budgets, int8-v4 KV (`--kv-v4`), `--dec-wire`, `--w4-rot`.
- `xenithium-probe model`: `--pf-exact-gate` and `--pf-dfctx-gate` (each prompt-read switch bit for bit against all of
  them off, then timing), `--dec-moe-wire`, `--count-experts`, `--rows 5..8` with `--dflash`.

## Tests

New host gates: `qwen4-host`, `qwen4-segments-host`, `thinking-effort-host`, `thinking-budget-host`, `kv-spill-host`,
`kv-spill-async-host`, `pf-merge-host`, `qwen38-mrope-host`, `pf-exact-host`, `pf-dfctx-host`, `moe-w8-host`; extended: `chat`,
`tokenizer`, `server`, `quant-host`, `moe-cpu-host` and the GPU gates (`qsa`, `gdn`, `moe`, `ple`, `head`, `w4kn`,
`dflash`, `wire`). Known: `thinking-budget-host` has four failing checks (forced-close cases of the thinking budget),
the same before and after this branch's clean-up; not investigated, so treat the forced close as less tested than the
rest. Also not implemented: a request with a structured-output constraint that hits the budget gets the whole close
string, not the bare end token. `server` has timing checks that can fail on a busy host (passes on a rerun).

Test data under `tests/data/` includes files from the public Qwen/Qwen4-35B-A3B repository and goldens made with
reference tools (transformers, tokenizers, jinja2, the Qwen4 reference encoder); some rules and test vectors follow
vLLM and SGLang. See NOTICE. `tests/data/qwen4/dflash2/config.json` is a synthetic fixture we wrote with the drafter's
sizes, not RadixArk's file (that repository's page lists Apache-2.0). The `dflash` gate also checks your own download when
`XENITHIUM_QWEN4_DFLASH2_DIR` points at it.

## Cookbook, proof and docs (this repository only)

- `docs/b70-cookbook.md`: build, bake, serve on one or two Arc Pro B70 cards, bench, results and known limits.
- `docs/drafting.md`: the DFlash 2 drafter (RadixArk), what we changed around it, acceptance and speed with it on and off.
- `scripts/b70/`: the cookbook's scripts (runtime download, build, bake, serve, bench, checks). They are new files.
- `scripts/install.sh`, `docs/install.md`: one command from a fresh Ubuntu 26.04 box to a served Qwen4-35B-A3B (checks,
  runtime, build, download with pinned revisions and sha256, bake, serve, smoke test, uninstall). It calls the
  `scripts/b70/` scripts. With 3 to 8 cards it runs several copies (default 2 cards each) behind `scripts/bline-router.py`
  (Python 3 standard library; one port, one API key, least-busy copy, same conversation to the same copy, health checks,
  429 when full); `scripts/bline-ctl.sh` starts, stops and restarts them. `scripts/data/*.sha256` list the pinned model
  files. New files; no engine code changed. Tests: `tests/install/` (fakes, host only).
  Later: `--pci LIST` (exact cards by PCI address; Level Zero numbers checked with a masked `xenithium-probe`),
  `--share-host` (beside other GPU programs on other cards; off by default, with a warning), `--no-serve` (steps 1-5
  only), `--model-dir` more than once; a card another program has open (its render node) is refused, also by
  `bline-ctl.sh` before it starts a copy; `BLINE_STOP_KILL=0` (stop never sends SIGKILL), `BLINE_RETRY_MIN` (a
  minimum pause before a copy is started again); a check for oneDNN's headers
  before the build; `XEN_ONEAPI` may name a conda / pip oneAPI environment (`scripts/oneapi-env.sh`).
  After the first run on real cards: the router turns Nagle off towards the client (TCP_NODELAY; one streaming user
  was 11 % slower through it: 296 vs 333 tok/s), and `bline-ctl.sh` waits `BLINE_STAGGER` only between copy starts, no
  longer after the last one (with `BLINE_STAGGER=60` the router came up after the installer's 30 s wait for it).
  After a review: with `--pci` / `--share-host` the Level Zero card numbers are never guessed (no probe answer: stop),
  and a masked probe that lists more cards than the mask is not taken as a check; `--share-host` stops when a card in
  use has no render node; a download or bake never writes into a `--model-dir` folder; `--uninstall` and a rerun stop
  and remove nothing when a server does not stop; the installer prints the measured 2 x 1-card total.
  Pre-baked download (5 Dec 2026): by default step 4 downloads the 4-bit model `nxtlvltech/Qwen4-35B-A3B-B-Line-int4` (about
  45 GB, built from Qwen's originals with `scripts/b70/bake.sh`) at a pinned revision into a `.part` folder, checks it (only the
  listed plain files, our `SHA256SUMS` identical to `scripts/data/qwen4-35b-a3b-bline-int4.sha256`, the format in
  `config.json`, the commit that added the format, every file's sha256), renames it into place and skips the bake;
  `--from-source` keeps the earlier path (Qwen's BF16 originals + `bake.sh`). While `install.sh` has no pinned revision it
  says so and does `--from-source`. The disk check wants about 60 GB (+1 GB drafter) instead of about 190 GB. The drafter
  still comes from RadixArk's page. Tests: `tests/install/` (fake hf serving fake baked files).
  The format check reads `ple_embedding_dtype` from `text_config`, where the bake writes it (it looked only at the top
  level, which the real 4-bit download does not have, so the default path stopped after the download; the fake had it
  at the top level).
  `--bits 8` (6 Dec 2026): the 8-bit experts instead: the pre-baked `nxtlvltech/Qwen4-35B-A3B-B-Line-int8` (about 60 GB)
  at a pinned revision, checked the same way against `scripts/data/qwen4-35b-a3b-bline-int8.sha256` (format `rtn8` /
  `w8r1`, commit `0b52ab5` / pre-rebase `7cf0ed9`), or `--from-source` with `BITS=8 bake.sh`; 2-card copies by default; the smoke test and
  summary use its served name `qwen4-35b-a3b-w8`. Without the flag nothing changes.
  8-bit on one card (6 Dec 2026, owner decision; no engine change): `--bits 8` is allowed with 1 card and with
  `--copies-of 1` (an odd last card becomes a 1-card copy, as with 4-bit), with one warning giving the measured speeds
  (142 tok/s for 1 user, 183 tok/s together for 4 users, on one Arc Pro B70). The RAM check wants the experts that do
  not fit the card in host RAM: 59 GiB free for the first 1-card 8-bit copy (30 + 21 + 8), 51 more for each further one;
  2-card copies need what 4-bit copies need. `scripts/b70/serve-1card.sh` serves a `w8r1` model with
  `XEN_W8_ONE_CARD=1` and the `qwen4-35b-a3b-w8` preset (vision off by default, as measured) instead of refusing it,
  and prints one speed note. Before this, both refused. The 4-bit paths are unchanged (the installer's dry-run output
  for 1-8 cards is byte-identical to before).
  Web UI (7 Dec 2026): a built-in localhost chat and status page at `/ui`. New: `scripts/bline_ui_lib.py` (the shared
  Python 3 standard-library pieces: the Prometheus scrape and the 6 s decode-rate window, the status payload, the
  security headers), `scripts/bline-ui.py` (the single-copy dashboard server, loopback only), the router's `/ui` and
  `/ui/api/status` routes, and `scripts/ui/index.html` (one self-contained page: Chat, Status, Setup and Models tabs).
  The key is typed once per tab (`sessionStorage`), sent only as a Bearer header, never in a URL or a log; `/ui` itself
  needs no key and the status payload names the key file's path, never its content. `install.sh` gains `--no-ui` and
  `--ui-port N`; `bline-ctl.sh` gains `logs ui`. Tests: `tests/install/test-ui.py` (offline), and `/ui`, `--no-ui` and
  key-leak checks in `test-router.py` and `test-install.sh`.
  Safe updates (8 Dec 2026): `scripts/bline-ctl.sh update` - a transactional day-2 upgrade
  (`git pull --ff-only`, or a release tarball whose sha256 is verified before extraction): it snapshots code, layout,
  settings and engine binaries first, stages the new engine before stopping anything, swaps it in, runs the live smoke
  test (one answered question plus a refused keyless request) and on any failure rolls code, engine binaries, layout
  and the running stack back; exit codes 0/1/2/3/4 (docs/install.md, "Updating B-Line"); `--check`, `--dry-run`,
  `--no-restart`, `--keep-backups`; a second update is refused with the running PID. Backups live under
  `~/.local/share/bline/backups/`; the snapshot of the last successful update is never pruned.
  `check-settings` (run quietly by `start`/`status`, never blocking) warns when a saved setting names a key this
  version does not know or a model file's preset changed since it was saved; a commit bump alone is an info, never a
  warning; `reset-settings` backs up first (sha256 manifest, `--restore` verifies and snapshots) and resets
  `copies.env` and the preset-backed model files only - custom files, weights, the key and the layout are never
  touched. `install.sh` writes `settings.meta` (so a fresh install starts clean) and `--uninstall` removes
  `settings.meta` and `backups/`. New files: `scripts/bline_update_lib.py`, `scripts/bline_settings.py`,
  `scripts/bline-update.py`; host-only tests: `tests/install/test-update-core.py`, `test-settings.py`,
  `test-update-e2e.py` (fakes; the e2e also checks the API key never reaches an output, a log or a backup). No engine
  code changed.
- `proof/`: the one-card measurement with raw stream logs, a recompute script and the client that ran it.
- `UPDATES.md`: dated log of later results.

## rc3: one engine for Qwen4 and Qwen3.8

The Qwen3.8 engine pieces of `q38-final` (the build behind the Qwen3.8 numbers) merged onto `release-rc2`, so one release serves both
models: host-staged card-to-card transport (`XEN_P2P_MODE=host|topo`, `XEN_SPIN_BACKOFF`, `XEN_HOST_*`, docs/transport.md),
the bf16 decode wire on four cards, 128-row decode steps (`--step-rows 128`, kMaxRows 128), the one-hop MoE combine, the
repetition stop (`--repetition-detection`), the markup guard (`--markup-guard`, Qwen3.8 only), `XEN_PF_LANES_MAX`, `XEN_DEC_OWNER_MIN_ROWS`,
`XEN_PLE_MLOCK`. Every switch keeps the old default of the model it did not come from: Qwen4 prompts still use the span encoder, the
guard is off for every arch but qwen38, the new wires and transports are opt-in. The card gates (greedy output identical to the previous builds on both models) passed; the numbers are in RELEASE-NOTES-rc3.md.

### rc3: the Qwen3.8 release layer

- `scripts/install.sh --model qwen4|qwen38` (default qwen4): for qwen38 the installer checks the PCIe root complexes with
  `scripts/b70/check-pcie-topo.py` (one root complex: direct peer transport; several or unknown: host-staged transport, and
  `--p2p peer` across root complexes is refused unless `--unsafe-cross-rc`), takes 4, 2 or 1 cards per copy, checks RAM and disk,
  downloads Intel's public checkpoint and Inco AI's drafter at pinned revisions (sha256 lists `scripts/data/qwen38-*.sha256`) or
  uses folders given with `--model-dir` (including B-Line's own checkpoint, found by its content), and serves with
  `scripts/b70/serve-qwen38.sh`. `scripts/bline-ctl.sh` and the router learned the qwen38 copies (`--max-inflight` from the slots).
- `docs/qwen38.md`, the README section, `docs/install.md` rows and `NOTICE` credits for Qwen, Intel AutoRound and Inco AI; the chat template
  `models/presets/qwen38-flash-next-chat_template.jinja`.
- `tests/install/`: the fake-machine installer suite covers both models, the topology checker and `--model-dir` with both checkpoint layouts.
