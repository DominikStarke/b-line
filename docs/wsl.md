# B-Line on Windows 11 with WSL2

<sub>B-Line, built on Niluthon's Xenithium. Added by nxtlvltech (not upstream; see NOTICE, CHANGES.md).</sub>

B-Line runs on Windows 11 through WSL2 (Windows' Linux VM) with Docker. This page is built on [**a Reddit r/IntelArc
user's WSL2 report**](https://www.reddit.com/r/IntelArc/comments/1ygd7sl/comment/19tunbdefk536/): Windows 11 + WSL2, Docker, Ubuntu 24.04, an Arc Pro B60 24 GB, Level Zero through `/dev/dxg`, no
xe driver, up to 299 tok/s on code. We have no Arc card on Windows ourselves: everything below the report's own numbers
is **not tested by us on Windows yet**. Tell us what you see (an issue with the server's first 60 lines and
`xenithium-bench run --suite quick` is ideal).

## What is different under WSL2

In WSL2 the card is not a PCI device of the Linux VM. Windows lends it through `/dev/dxg` (GPU paravirtualization), the
Level Zero driver talks to it through Windows' libraries in `/usr/lib/wsl/lib`, and there is no `xe` kernel driver, no
`/dev/dri` and no sysfs entry for the card. The report found four things:

| | what happened | what B-Line does now (WSL2 mode) |
| --- | --- | --- |
| 1 | The free VRAM cannot be read ("sysman free VRAM unavailable"), so the hot-expert count had to be set by hand. On the B60 at a 128K context 9,500 of 10,240 hot experts worked, all 10,240 ended in `DEVICE_LOST`, 8,500 was safe with vision on. | The engine budgets from the card's **total** memory, which Level Zero still reports, less what the server itself has allocated and a margin. The hot-expert count is then chosen as on Linux: whatever fits. |
| 2 | The default 1M-token KV pool overflowed silently into Windows' shared (system) memory: 20-44 tok/s instead of 270+. | `scripts/start-server.sh` caps the context and the KV pool at 131,072 tokens unless you set them yourself. |
| 3 | After about 4 minutes idle Windows paged the card's memory out, and replies were garbage (`!!!!!`) until a restart. A 1-token request every 45 s prevented it. | The server sends itself a 1-token request after 30 s without traffic, and checks its answer. |
| 4 | WSL shut the distro down when no session was open. | Settings below (`.wslconfig`, systemd). |

## WSL2 mode

The server turns WSL2 mode on by itself when `/dev/dxg` exists and the kernel is Microsoft's or no `xe` driver is
loaded (a Docker container under WSL2 sees the same kernel and the `/dev/dxg` it was given). The first lines of the log
say so:

```
start-server: WSL2 mode: context 1048576 -> 131072 tokens (XEN_WSL_CONTEXT_CAP; set XEN_CONTEXT yourself to go past it, docs/wsl.md)
start-server: WSL2 mode: KV pool 1048576 -> 131072 tokens (a pool past the card's memory spills into Windows' shared memory: 20-44 tok/s instead of 270+; docs/wsl.md)
start-server: WSL2 mode on: hot experts sized from the card's total memory, idle keep-alive every 30 s (docs/wsl.md)
server: WSL2 mode on (--wsl / XEN_WSL) (/dev/dxg, Microsoft kernel, no xe driver): free VRAM is estimated from the card's total less a 1.00 GiB margin (XEN_WSL_VRAM_MARGIN_GIB); idle keep-alive every 30 s idle (docs/wsl.md)
l0: WSL2 mode: sysman reads no free memory here; <card name> budgets from Level Zero's total T GiB, less H GiB this process holds and a 1.00 GiB margin: F GiB free now (an estimate; docs/wsl.md)
...
server: model loaded in ... hot experts NNNN of 10240 ...
```

(T, H, F and NNNN are what your card and settings give.) Outside WSL2 nothing of this applies: native Linux is
unchanged.

| setting | default | what it does |
| --- | --- | --- |
| `XEN_WSL` (`--wsl`) | `auto` | `auto` detects, `on` / `1` forces WSL2 mode on (a VM the check misses), `off` / `0` forces it off. Anything else is refused. |
| `XEN_WSL_VRAM_MARGIN_GIB` | `1.0` | GiB kept below the estimate besides what the server holds (0 to 16). Raise it if the card also drives your monitors (Windows keeps the desktop's memory on it), lower it for more hot experts. |
| `XEN_WSL_CONTEXT_CAP` | `131072` | the cap `start-server.sh` puts on a context or KV pool you did not set yourself; `off` = no cap. Your own `XEN_CONTEXT` / `XEN_KV_POOL_TOKENS` (in the environment or `server.env`) are always kept. |
| `XEN_WSL_KEEPALIVE_S` (`--wsl-keepalive-s`) | 30 in WSL2 mode, 0 elsewhere | seconds without a request before the server sends itself a 1-token request; `0` = off. |

### How the hot-expert count is chosen

On Linux the engine reads the card's free memory (sysman) after the weights, the KV pool, the drafter and the states
are in place, keeps `XEN_RESERVE` free, and keeps as many experts on the card as the rest holds (a `XEN_HOT` you set is a
ceiling: it is cut to what fits, and the log says so). Under WSL2 sysman reads no free memory, so the free memory is an
estimate instead:

    free = Level Zero's total for the card - the device memory the server has allocated so far - XEN_WSL_VRAM_MARGIN_GIB

- Level Zero's total is already below sysman's figure (a B70: 30.30 GiB against 31.89 GiB), so the estimate starts about
  1.6 GiB lower than Linux would read, plus the margin. One GiB is about 660 hot experts of Qwen4-35B-A3B (4-bit), so
  expect roughly 1,000-1,700 fewer hot experts than a native Linux load with the same settings. On the report's card
  that lands below the 9,500 that worked. Fewer hot experts are a little slower (the rest are read from host RAM), never
  wrong.
- A total larger than the card table's figure for that card (a driver that counts the shared system memory Windows
  lends) is cut to the table's (B60: 22.30 GiB, B70 / B65: 30.30 GiB).
- The allocation count sees the server's own buffers (weights, experts, the KV pool, staging), not the SYCL runtime's
  internal ones or a desktop on the same card: that is what the margin is for.
- More hot experts by hand: `XEN_WSL_VRAM_MARGIN_GIB=0.5`, or a ceiling with `XEN_HOT=9500` (the most that worked in
  the report at a 128K context; 8,500 was safe with vision on). All 10,240 ended in `DEVICE_LOST` there.
- The 24 GB presets (`qwen4-35b-a3b-24gb`, `-24gb-vision`, [install.md](install.md#one-24-gb-card)) carry those
  ceilings.

### The idle keep-alive and the answer check

With nothing running, waiting or being read for 30 s, the server submits one request of its own: the prompt `The
capital of France is`, greedy, one token. No client sees it; `/metrics` counts it (`xenithium:idle_keepalive_total`).
A healthy card gives the same token every time, so the first answer is kept, and a later one that differs is logged as
a loud warning and counted (`xenithium:idle_keepalive_mismatches_total`):

```
server: WARNING the idle keep-alive's check answered token B "...", not A "..." as before.
server: WARNING The card's memory looks wrong (WSL2: Windows paged it out while idle and it came back wrong). ...
```

Restart the server when you see it. Independent of WSL2, a reply that is one punctuation token 32 or more times in a row
(the report's `!!!!!`) logs a warning too and is counted in `xenithium:garbage_replies_total`.

What the keep-alive costs: one forward pass of a 6-token prompt every 30 s while idle. It also counts in the server's
request and token counters.

## Setting it up (Docker)

`scripts/install.sh` sets up native Linux only; under WSL2 it stops and points here. The Docker route:

1. Windows 11 with Intel's current Arc Pro graphics driver, and WSL2 with an Ubuntu 24.04 distro (`wsl --install -d
   Ubuntu-24.04`). In the distro, `ls -l /dev/dxg` must show the device.
2. Docker Engine installed inside the distro (Docker Desktop's WSL2 back end may work too; nobody has told us yet) and
   Docker Compose 2.24.4 or newer (`docker compose version`).
3. In the distro: clone B-Line, put the model where `server.env` points (`docs/install.md`, step 4, or
   `scripts/download-model.sh`), then pull the prebuilt image and start the server - no local compiling: the image
   `ghcr.io/nxtlvlyt/b-line:<version>` carries the engine, the SYCL runtime, the Level Zero loader and the GPU driver
   (the release CI publishes it; until a tag exists, build locally instead: `scripts/docker.sh build`,
   [docker.md](docker.md)):
   ```
   scripts/docker.sh pull && scripts/docker.sh up -d server
   scripts/docker.sh logs -f server     # "WSL2 mode on", then "serving on http://..."
   ```
   (The Web UI runs in the same way: `scripts/docker.sh --profile ui up -d`, then `http://127.0.0.1:8001/ui`;
   [docker.md](docker.md).)
   `scripts/docker.sh` adds `compose.wsl.yaml` by itself when it finds `/dev/dxg` and no `/dev/dri`
   (`XEN_COMPOSE_WSL=1` / `0` forces it). That file gives the container `/dev/dxg` in place of `/dev/dri`, mounts
   `/usr/lib/wsl` read-only (the entry point adds `/usr/lib/wsl/lib` to the library path when `/dev/dxg` is there) and
   sets `XEN_WSL=1`. By hand: `docker compose -f compose.yaml -f compose.wsl.yaml up -d server`.
4. One 24 GB card: `XEN_MODEL_ENV=qwen4-35b-a3b-24gb` and `XEN_Q38_TP=1` in `server.env` take the 24 GB preset
   (`-24gb-vision` with images).

## Keeping WSL and the card awake

WSL stops a distro that has no open session after a while, and stops the VM after the last distro. Settings for
`%UserProfile%\.wslconfig` (Microsoft's documentation, "Advanced settings configuration in WSL"; run `wsl --shutdown`
and wait about 8 seconds after a change):

```
[wsl2]
# the VM's RAM: 50 % of Windows' RAM unless set. Qwen4 wants about 29 GiB per copy free in the VM
# (the 21 GB table + room); on a 64 GB box with one copy, e.g.:
memory=48GB
# ms the VM stays up once no distro runs (default 60000, Windows 11 only); with the distro kept alive below it does
# not come into play, a long value is a second guard
vmIdleTimeout=86400000

[general]
# ms a distro with nothing open stays up (default 15000); -1 = never shut it down by itself
instanceIdleTimeout=-1
```

- With systemd on in the distro (`/etc/wsl.conf`: `[boot]` `systemd=true`) Docker starts with the distro and restarts
  the container (`restart: unless-stopped` in your own override, or `scripts/docker.sh up -d server` from a Windows
  scheduled task such as `wsl -d Ubuntu-24.04 -- bash -lc 'cd ~/b-line && scripts/docker.sh up -d server'`).
- Under 48 GB of VM memory: `XEN_PLE_RESIDENT=0` and `XEN_PREFIX_CACHE_GIB=3` in `server.env` (the low-RAM settings,
  [install.md](install.md#low-ram-hosts-32-gb-system-ram)).
- The server's own keep-alive covers the card's memory; `instanceIdleTimeout` covers the distro. Both are needed.

## Testing on Linux

Two parts can be checked on a native Linux card. `XEN_WSL=1 XEN_WSL_ESTIMATE=1` (a test switch) makes the engine use
the estimate even though sysman reads the card: the `l0: WSL2 mode` line and the `hot experts N of 10240` it chose can
then be set beside the count sysman gives the same settings without the switch. `XEN_WSL=1` alone turns on the
128K cap and the keep-alive (watch `xenithium:idle_keepalive_total` grow while idle, and the first-check log line).

## What we ask WSL2 users to test

We could not run any of this on Windows. If you have an Arc card there:

1. Start with the defaults and send the log's first lines up to `serving on` (the `WSL2 mode`, `l0: WSL2 mode` and `hot
   experts N of 10240` lines): the estimate's total and the hot count it chose.
2. `xenithium-bench run --suite quick` (or the web page's Benchmark tab), then the same with `XEN_WSL_VRAM_MARGIN_GIB=0.5`
   and with `XEN_HOT=9500`: speed, and any `DEVICE_LOST`.
3. Leave it idle for 10 minutes, then ask something: is the reply normal, and does the log show any keep-alive WARNING?
   Then once with `XEN_WSL_KEEPALIVE_S=0` (to see that the check catches the page-out).
4. Vision on (`qwen4-35b-a3b-24gb-vision`): one image request.
5. `scripts/docker.sh up` without editing anything: did `compose.wsl.yaml` apply by itself?
