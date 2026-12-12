# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#
# Shared B-Line UI library: Prometheus text parser, rolling MetricsTracker,
# Intel "xe" hwmon reader, /ui/api/status payload builder, UI HTML loader, and
# the GET /ui security headers from the B-Line UX spec (section 2.4).
#
# Python stdlib only. Works under `python3 -I` (isolated mode): consumers load
# this file with importlib.util.spec_from_file_location rooted at
# os.path.dirname(os.path.abspath(__file__)) -- see load_sibling(), which does
# exactly that for repo-local siblings.
#
# Parity references (same repo, branch ux-2):
#   * parse_prometheus  <-> tools/launch/proc.cpp:331-348 (parse_metrics)
#   * MetricsTracker    <-> tools/launch/app.cpp:455-466 (counter-reset + rolling rate + peak)
#   * read_gpu_hwmon    <-> tools/launch/gpu.cpp:32-76 (read_gpus) + gpu.cpp:78-81 (power_between)
#
# API:
#   parse_prometheus(text) -> dict[str, float]
#   MetricsTracker: update(copy_id, metrics, now), decode_tps(copy_id),
#                   peak_tps(copy_id), total_decode_tps(),
#                   gpu_power(card, energy_uj, now)
#   power_between(energy0_uj, energy1_uj, seconds) -> float  (-1.0 = invalid)
#   read_gpu_hwmon(sysfs_root="/sys", tracker=None, now=None) -> list[dict]
#   scrape_copy_metrics(host, port, timeout=1.5) -> tuple[bool, dict]
#   build_status_payload(mode, api_base, key_file_path, copies, waiting,
#                        tracker=None, sysfs_root="/sys") -> dict
#   load_ui_html(path) -> bytes
#   load_sibling(module_name) -> module | None
#   UI_SECURITY_HEADERS  (exact CSP from section 2.4)
#   DrmVram(proc_root): VRAM held per card by this user's programs (DRM fdinfo)
#   GpuLive(sysfs_root, proc_root): per-card power, busy %, clock, VRAM between two reads
#   MetricsHistory(source, ...): the Metrics tab's ring buffer (GET /ui/api/metrics), sampled
#                                only while someone reads it

import collections
import http.client
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import threading
import time

__all__ = [
    "BenchRunner",
    "bench_summary",
    "parse_prometheus",
    "MetricsTracker",
    "power_between",
    "read_gpu_hwmon",
    "scrape_copy_metrics",
    "build_status_payload",
    "load_ui_html",
    "load_sibling",
    "UI_SECURITY_HEADERS",
    "CSP",
    "WINDOW_S",
    "GENERATION_METRIC",
    "DrmVram",
    "GpuLive",
    "MetricsHistory",
    "parse_since",
]

# --- section 2.4: GET /ui static shell headers (exact strings from the spec) ---
CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'"
)
UI_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": CSP,
}

# 6 s sliding window (parent spec: "6 s sliding window of (monotonic_ts,
# generation_tokens_total) per backend").
WINDOW_S = 6.0

# The counter the decode rate is computed from (src/server/server.cpp emits it).
GENERATION_METRIC = "vllm:generation_tokens_total"

# C strtod()-style numeric prefix: optional sign, inf/nan words, or a decimal
# significand with optional exponent. Matching at position 0 mirrors strtod's
# "parse the longest numeric prefix, reject if none" contract. C strtod skips
# leading isspace() characters first; _strtod_prefix() does that with _C_WS
# before matching. Hex floats (0x1p3) are intentionally unsupported: Prometheus
# exposition never emits them.
_NUM_RE = re.compile(
    r"[-+]?(?:inf(?:inity)?|nan|(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?)",
    re.IGNORECASE,
)

# The characters C isspace() accepts and strtod() skips before parsing; kept
# ASCII-only so a Unicode space is NOT treated as skippable (C locale).
_C_WS = " \t\n\v\f\r"


def _strtod_prefix(token):
    """Parse a C strtod()-style numeric prefix of `token`.

    Returns the float value, or None when nothing numeric parses (leading
    garbage). Mirrors proc.cpp:343-344: strtod("42abc") -> 42.0 accepted,
    strtod("abc") -> e == start -> rejected. Leading C whitespace is skipped
    first, exactly as C strtod does, so " \t42" -> 42.0 and a whitespace-only
    token is rejected (gpu.cpp:24 rejects an empty line the same way).
    """
    m = _NUM_RE.match(token.lstrip(_C_WS))
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def parse_prometheus(text):
    """Parse Prometheus text exposition into {metric_name: summed_value}.

    Exact parity with tools/launch/proc.cpp:331-348:
      * empty lines and lines starting with '#' (HELP/TYPE) are skipped;
      * the metric name is everything up to the first '{' or space;
      * the value is the numeric prefix of the text after the LAST space on
        the line -- so label sets containing spaces inside quoted values still
        parse; a line with no space, or whose last space sits inside the name
        region, is skipped;
      * label variants of the same metric name are summed.
    """
    out = {}
    if text is None:
        return out
    for line in text.split("\n"):
        if not line or line[0] == "#":
            continue
        end = 0
        n = len(line)
        while end < n and line[end] != "{" and line[end] != " ":
            end += 1
        name = line[:end]
        v = line.rfind(" ")
        if v == -1 or v < end:
            continue
        x = _strtod_prefix(line[v + 1:])
        if x is None:
            continue
        out[name] = out.get(name, 0.0) + x
    return out


def power_between(energy0_uj, energy1_uj, seconds):
    """Watts between two energy counters (uJ) over `seconds`.

    Parity with power_between() in tools/launch/gpu.cpp: non-positive elapsed
    time or a decreasing counter -> -1.0 (the sentinel; the payload maps it to
    null).
    """
    if seconds <= 0.0 or energy1_uj < energy0_uj:
        return -1.0
    return float(energy1_uj - energy0_uj) / 1e6 / seconds


class MetricsTracker:
    """Rolling decode-rate tracker for router copies + per-GPU-card energy.

    One 6 s sliding window of (monotonic_ts, generation_tokens_total) per
    backend id. Timestamps are injected by the caller -- no sleeps anywhere.

    * Counter-reset parity with tools/launch/app.cpp:455-466: when the incoming
      generation_tokens_total is lower than the last recorded sample, the
      backend restarted its counter and the window is cleared.
    * Window trim: samples older than window_s relative to the newest injected
      timestamp are dropped, so a fully expired window yields 0.0 -- the strict
      reading of the spec's "6 s sliding window ... window expiry -> 0".
      (app.cpp keeps its last two samples instead; that is the one intentional
      divergence here, called out because the acceptance criterion demands it.)
    """

    def __init__(self, window_s=WINDOW_S):
        self.window_s = float(window_s)
        self._samples = {}  # copy_id -> deque[(ts, generation_tokens_total)]
        self._tps = {}      # copy_id -> last computed rate
        self._peak = {}     # copy_id -> max rate ever seen
        self._energy = {}   # card -> (ts, energy_uj)

    def update(self, copy_id, metrics, now):
        """Record one scrape for `copy_id` at monotonic timestamp `now`.

        Returns the decode_tps computed from the window after this sample.
        """
        gen = float(metrics.get(GENERATION_METRIC, 0.0)) if metrics else 0.0
        now = float(now)
        dq = self._samples.setdefault(copy_id, collections.deque())
        if dq and gen < dq[-1][1]:
            dq.clear()  # the backend restarted: its counter began again (app.cpp:458)
        dq.append((now, gen))
        while len(dq) > 1 and now - dq[0][0] > self.window_s:
            dq.popleft()
        tps = 0.0
        if len(dq) > 1:
            dt = dq[-1][0] - dq[0][0]
            if dt > 0.0:
                tps = (dq[-1][1] - dq[0][1]) / dt
        self._tps[copy_id] = tps
        self._peak[copy_id] = max(self._peak.get(copy_id, 0.0), tps)
        return tps

    def decode_tps(self, copy_id):
        """Last computed decode tokens/s for `copy_id` (0.0 if never updated)."""
        return self._tps.get(copy_id, 0.0)

    def peak_tps(self, copy_id):
        """Highest decode tokens/s ever seen for `copy_id`."""
        return self._peak.get(copy_id, 0.0)

    def total_decode_tps(self):
        """Sum of the last computed decode rates across all backends."""
        return sum(self._tps.values())

    def gpu_power(self, card, energy_uj, now):
        """Feed one energy_uj sample for GPU `card` at monotonic `now`.

        Returns live watts, or None when no delta can be computed yet (first
        poll for that card, or power_between()'s invalid-interval sentinel).
        """
        prev = self._energy.get(card)
        self._energy[card] = (float(now), int(energy_uj))
        if prev is None:
            return None
        w = power_between(prev[1], int(energy_uj), float(now) - prev[0])
        return None if w < 0.0 else w


def _read_line(dirname, filename):
    """First line of a sysfs file, trailing whitespace trimmed (parity with
    read_line() in tools/launch/gpu.cpp); None when the file is unreadable."""
    try:
        with open(os.path.join(dirname, filename), "r", encoding="utf-8",
                  errors="replace") as f:
            line = f.readline()
    except OSError:
        return None
    return line.rstrip("\r\n ")


def _read_num(dirname, filename):
    """Numeric value of a sysfs file with strtod() prefix semantics (parity
    with read_num() in tools/launch/gpu.cpp); None when unreadable, empty, or
    leading garbage."""
    s = _read_line(dirname, filename)
    if not s:
        return None
    return _strtod_prefix(s)


def read_gpu_hwmon(sysfs_root="/sys", tracker=None, now=None):
    """Scan <sysfs_root>/class/drm/card*/device/hwmon/hwmon* for Intel 'xe'
    GPU sensors. Parity with read_gpus() in tools/launch/gpu.cpp:32-76.

    * only `card<digits>` entries are considered (renderD*, card0-DP-1, and a
      bare "card" are skipped, exactly like the C++ card-name filter);
    * the hwmon `name` file must read exactly "xe" -- non-xe sensors (i915,
      coretemp, ...) are skipped;
    * the FIRST matching hwmon per card wins (break, like gpu.cpp);
    * bdf is basename(realpath(<card>/device)) -- the symlink target on real
      sysfs ("" if realpath fails);
    * temp*_label "pkg"/"vram" -> temp*_input / 1000.0; power1_cap / 1e6;
      fan1_input -> int; energy*_label == "card" (i = 1..4) -> energy*_input;
    * when `tracker` is a MetricsTracker and the card exposes a card-energy
      counter, live power_w comes from the tracker's previous
      (energy_uj, monotonic_ts) for that card -- the first poll yields None;
    * returns [] cleanly when any path is missing or unreadable.
    """
    gpus = []
    if now is None:
        now = time.monotonic()
    now = float(now)
    drm_root = os.path.join(sysfs_root, "class", "drm")
    try:
        names = sorted(os.listdir(drm_root))
    except OSError:
        return []
    for name in names:
        # gpu.cpp filter: name.size() >= 5, starts with "card", and every char
        # from index 4 on is an ASCII digit.
        if not name.startswith("card") or len(name) < 5:
            continue
        suffix = name[4:]
        if not suffix or any(c not in "0123456789" for c in suffix):
            continue
        card = int(suffix)
        dev = os.path.join(drm_root, name, "device")
        hwmon_root = os.path.join(dev, "hwmon")
        try:
            hwmon_names = sorted(os.listdir(hwmon_root))
        except OSError:
            continue
        for hwmon_name in hwmon_names:
            hw = os.path.join(hwmon_root, hwmon_name)
            if _read_line(hw, "name") != "xe":
                continue
            try:
                bdf = os.path.basename(os.path.realpath(dev))
            except OSError:
                bdf = ""
            cap = _read_num(hw, "power1_cap")
            fan = _read_num(hw, "fan1_input")
            temp_pkg = None
            temp_vram = None
            try:
                hw_files = sorted(os.listdir(hw))
            except OSError:
                hw_files = []
            for fn in hw_files:
                # gpu.cpp: prefix "temp", size >= 7, suffix "_label".
                if not fn.startswith("temp") or len(fn) < 7 or not fn.endswith("_label"):
                    continue
                label = _read_line(hw, fn)
                if label not in ("pkg", "vram"):
                    continue
                v = _read_num(hw, fn[:-len("_label")] + "_input")
                if v is None:
                    continue
                if label == "pkg":
                    temp_pkg = v / 1000.0
                else:
                    temp_vram = v / 1000.0
            energy_uj = None
            for i in range(1, 5):  # energy1..energy4, like gpu.cpp
                if _read_line(hw, "energy%d_label" % i) != "card":
                    continue
                v = _read_num(hw, "energy%d_input" % i)
                if v is not None and v >= 0:
                    energy_uj = int(v)
                break
            power_w = None
            if tracker is not None and energy_uj is not None:
                power_w = tracker.gpu_power(card, energy_uj, now)
            gpus.append({
                "card": card,
                "bdf": bdf,
                "temp_pkg_c": temp_pkg,
                "temp_vram_c": temp_vram,
                "power_w": power_w,
                "cap_w": cap / 1e6 if cap is not None else None,
                "fan_rpm": int(fan) if fan is not None else None,
            })
            break  # first matching hwmon per card wins (gpu.cpp)
    gpus.sort(key=lambda g: g["card"])
    return gpus


def scrape_copy_metrics(host, port, timeout=1.5):
    """GET http://host:port/metrics via http.client.

    Returns (True, {metric: value}) on HTTP 200, (False, {}) on any other
    status or any socket/HTTP failure -- never raises, so the router's health
    loop can treat a metrics scrape as non-fatal.
    """
    conn = None
    try:
        conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
        conn.request("GET", "/metrics")
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            return (False, {})
        return (True, parse_prometheus(body.decode("utf-8", "replace")))
    except (OSError, http.client.HTTPException, ValueError):
        return (False, {})
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _finite(v):
    """Return v as a float only when it is a finite number, else None (keeps
    NaN / Infinity out of the JSON payload)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def _as_int(v):
    """Render a parsed numeric value as int when it is integral (the section
    2.4 schema shows counters as integers); non-integral floats pass through
    unchanged; None / non-numeric / non-finite -> None."""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    i = int(f)
    return i if f == i else f


def build_status_payload(mode, api_base, key_file_path, copies, waiting,
                         tracker=None, sysfs_root="/sys"):
    """Assemble the section 2.4 GET /ui/api/status dict.

    `copies`: iterable of dicts with the router's per-copy state:
        {"name", "url", "up", "inflight", "served", "last_error",
         "metrics": dict | None}
    Unavailable values are null; `gpus` is [] when no 'xe' hwmon entries exist
    (or sysfs_root is falsy). key_file_path is a PATH STRING ONLY -- key
    content never appears in this payload and is never printed.
    """
    out_copies = []
    for c in copies or []:
        metrics = c.get("metrics") if isinstance(c, dict) else None
        m = metrics if isinstance(metrics, dict) else {}
        name = c.get("name", "")
        tps = tracker.decode_tps(name) if tracker is not None else None
        queries = m.get("vllm:prefix_cache_queries_total")
        hits = m.get("vllm:prefix_cache_hits_total")
        hit_rate = None
        if queries is not None and hits is not None and queries > 0:
            hit_rate = hits / queries
        rss = m.get("process_resident_memory_bytes")
        out_copies.append({
            "name": name,
            "url": c.get("url", ""),
            "up": bool(c.get("up", False)),
            "inflight": _as_int(c.get("inflight", 0)),
            "served": _as_int(c.get("served", 0)),
            "last_error": c.get("last_error", ""),
            "metrics_ok": metrics is not None,
            "running": _as_int(m.get("vllm:num_requests_running")),
            "waiting": _as_int(m.get("vllm:num_requests_waiting")),
            "slots": _as_int(m.get("xenithium:request_slots")),
            "decode_tps": tps,
            "kv_used_perc": _finite(m.get("vllm:kv_cache_usage_perc")),
            "kv_used_tokens": _as_int(m.get("xenithium:kv_used_tokens")),
            "kv_pool_tokens": _as_int(m.get("xenithium:kv_pool_tokens")),
            "prefix_hit_rate": hit_rate,
            "prompt_tokens_total": _as_int(m.get("vllm:prompt_tokens_total")),
            "generation_tokens_total": _as_int(m.get(GENERATION_METRIC)),
            "rss_gib": rss / (1024.0 ** 3) if rss is not None else None,
        })
    gpus = read_gpu_hwmon(sysfs_root, tracker=tracker) if sysfs_root else []
    return {
        "schema_version": 1,
        "mode": mode,
        "credit": "B-Line, built on Niluthon's Xenithium",
        "api_base_url": api_base,
        "key_file_path": key_file_path,
        "waiting": _as_int(waiting),
        "total_decode_tps": tracker.total_decode_tps() if tracker is not None else None,
        "copies": out_copies,
        "gpus": gpus,
    }


def build_models_payload(repo_dir, sysfs_root="/sys", meminfo_path=None, models_root=None, bline_home=None):
    """Assemble the GET /ui/api/models dict: {"hardware": {...}, "models": [...]}.

    Loads scripts/bline-models.py (the picker CLI) from repo_dir with
    importlib.util.spec_from_file_location and reuses its catalog/fit helpers
    (sys.dont_write_bytecode = True, the repo rule for sibling scripts under
    `python3 -I`), so the API answers with the same verdicts the CLI gives. The
    hardware dict is whitelisted to its non-path fields plus the $MODELS_DIR
    basename: the payload never carries an absolute local path beyond that
    basename, and never an API key or the key file path. Raises RuntimeError
    when the picker, its library or the catalog cannot be loaded; the route
    answers 503 then.
    """
    sys.dont_write_bytecode = True
    cli_path = os.path.join(repo_dir, "scripts", "bline-models.py")
    if not os.path.isfile(cli_path):
        raise RuntimeError("bline-models.py is not next to bline_ui_lib.py")
    spec = importlib.util.spec_from_file_location("bline_models_cli", cli_path)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    try:
        lib = cli.load_lib()
        _catalog, entries = cli.load_catalog()
    except SystemExit as exc:   # the CLI exits 2 with a message on stderr; the server answers 503 instead
        raise RuntimeError("the model picker could not load its library or catalog") from exc
    hw = cli.call(lib.detect_hardware, sysfs=sysfs_root, meminfo=meminfo_path,
                  models_root=models_root, bline_home=bline_home)
    view = cli.installed_map(lib, models_root)
    models = []
    for entry in entries:
        state = cli.state_of(entry, view)
        models.append(cli.payload(entry, state, cli.fit_of(lib, entry, hw, state)))
    hardware = {k: hw.get(k) for k in ("cards", "card_count", "ram_total_gib",
                                       "ram_available_gib", "disk_free_gib", "layout_running")}
    root = str(hw.get("models_root") or "")
    hardware["models_dir"] = os.path.basename(root.rstrip("/")) or None
    return {"hardware": hardware, "models": models}


def load_ui_html(path):
    """Read the UI shell as bytes (for GET /ui). Raises OSError on missing
    files; the serving route decides how to degrade (404)."""
    with open(path, "rb") as f:
        return f.read()


def load_sibling(module_name):
    """Load a sibling .py file from THIS library's own directory via
    importlib.util -- the pattern that works under `python3 -I`, where
    sys.path cannot find repo-local modules.

    load_sibling("bline-router") -> module, or None when the file is absent.
    """
    sys.dont_write_bytecode = True
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, module_name + ".py")
    if not os.path.isfile(path):
        return None
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- the Benchmark tab: xenithium-bench's quick suite, started from the browser -----------------------------------------
# POST /ui/api/bench {"action": "start" | "stop"} and GET /ui/api/bench (both behind the key, as /ui/api/status). The page
# can start ONE thing: `xenithium-bench run --suite quick` against this endpoint (about 3 minutes; the launcher's Bench
# tab runs the same command, tools/launch/bench.cpp), stop it, and read its results. No suite, URL, flag or path comes
# from the browser. The key goes to the benchmark in its environment (XEN_BENCH_API_KEY), never on its command line, and
# is cut out of every log line the page is shown. Runs land where the launcher's Bench tab reads them
# ($XEN_BENCH_RUNS, else ~/.xenithium/bench/runs), named <time>-ui-quick.
BENCH_SUITE = "quick"
BENCH_TAG = "ui-quick"
BENCH_LOG_LINES = 14


def default_bench_runs():
    return os.environ.get("XEN_BENCH_RUNS") or os.path.join(os.path.expanduser("~"), ".xenithium", "bench", "runs")


def _num_or_none(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def bench_summary(results):
    """The headline numbers of a xenithium-bench results.json (its `summary`, the fields the launcher's Bench tab reads),
    whitelisted: numbers and short labels only, nothing else of the run file (no notes, no paths)."""
    if not isinstance(results, dict) or results.get("tool") != "xenithium-bench":
        return None
    summ = results.get("summary") if isinstance(results.get("summary"), dict) else {}
    env = results.get("env") if isinstance(results.get("env"), dict) else {}
    config = results.get("config") if isinstance(results.get("config"), dict) else {}

    def label(v):
        return str(v)[:64] if isinstance(v, (str, int, float)) and not isinstance(v, bool) else None

    def pairs(key, name_key, value_key, extra=None):
        out = []
        for item in summ.get(key) or []:
            if not isinstance(item, dict):
                continue
            row = {name_key: label(item.get(name_key)), value_key: _num_or_none(item.get(value_key))}
            if extra:
                row[extra] = _num_or_none(item.get(extra))
            out.append(row)
        return out[:32]

    return {
        "model": label(env.get("model")),
        "timestamp": label(env.get("timestamp")),
        "suite": label(config.get("suite")) or BENCH_SUITE,
        "decode_tps": _num_or_none(summ.get("decode_tps")),
        "decode_mix": label(summ.get("decode_mix")),
        "decode_mixes": pairs("decode_mixes", "mix", "decode_tps"),
        "decode_by_category": pairs("decode_by_category", "category", "decode_tps"),
        "concurrency": pairs("concurrency", "streams", "total_tps"),
        "prefill": pairs("prefill", "depth", "prefill_tps", "ttft_ms"),
        "deep_decode": pairs("deep_decode", "depth", "decode_tps", "ttft_ms"),
        "peak_total_tps": _num_or_none(summ.get("peak_total_tps")),
        "best_tokens_per_joule": _num_or_none(summ.get("best_tokens_per_joule")),
        "quality_pct": _num_or_none(summ.get("quality_pct")),
    }


class BenchRunner:
    """One benchmark at a time for the page. bench_bin: the xenithium-bench binary; runs_dir: where its runs go; url: the
    API base it measures (this endpoint); key: the API key or None. Thread-safe (the HTTP server is threaded)."""

    def __init__(self, bench_bin, runs_dir, url, key=None, clock=time.time):
        self.bench_bin, self.runs_dir, self.url, self.key, self.clock = bench_bin, runs_dir, url, key, clock
        self.lock = threading.Lock()
        self.proc = None
        self.started = None
        self.ended = None
        self.log_path = None
        self.state = "idle"     # idle | running | done | failed | stopped
        self.rc = None

    def _redact(self, text):
        if self.key:
            text = text.replace(self.key, "(hidden)")
        return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)

    def _poll_locked(self):
        if self.proc is not None and self.state == "running":
            rc = self.proc.poll()
            if rc is not None:
                self.rc = rc
                self.ended = self.clock()
                self.state = "done" if rc == 0 else "failed"
                self.proc = None

    def start(self):
        """(http status, payload): 202 started, 409 one is running, 503 the benchmark tool is not built here."""
        with self.lock:
            self._poll_locked()
            if self.state == "running":
                return 409, {"error": {"message": "a benchmark is already running", "type": "conflict", "code": 409}}
            if not (os.path.isfile(self.bench_bin) and os.access(self.bench_bin, os.X_OK)):
                return 503, {"error": {"message": "xenithium-bench is not built here (scripts/build-host.sh xenithium-bench)",
                                       "type": "server_error", "code": 503}}
            os.makedirs(self.runs_dir, mode=0o700, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.clock()))
            self.log_path = os.path.join(self.runs_dir, ".%s-%d-%s.log" % (stamp, os.getpid(), BENCH_TAG))
            env = dict(os.environ)
            env.pop("OPENAI_API_KEY", None)
            env.pop("XEN_BENCH_API_KEY", None)
            if self.key:
                env["XEN_BENCH_API_KEY"] = self.key
            argv = [self.bench_bin, "run", "--url", self.url, "--suite", BENCH_SUITE, "--name", BENCH_TAG, "--out", self.runs_dir]
            fd = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as logf:
                self.proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
                                             env=env, cwd=self.runs_dir, start_new_session=True, close_fds=True)
            self.started, self.ended, self.rc, self.state = self.clock(), None, None, "running"
            return 202, {"state": "running", "suite": BENCH_SUITE}

    def stop(self):
        with self.lock:
            self._poll_locked()
            if self.state != "running" or self.proc is None:
                return 409, {"error": {"message": "no benchmark is running", "type": "conflict", "code": 409}}
            try:
                self.proc.terminate()
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
            self.rc = self.proc.returncode
            self.proc = None
            self.ended = self.clock()
            self.state = "stopped"
            return 200, {"state": "stopped"}

    def _log_tail(self):
        if not self.log_path:
            return []
        try:
            with open(self.log_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 16384))
                text = f.read().decode("utf-8", "replace")
        except OSError:
            return []
        lines = [self._redact(l)[:300] for l in text.replace("\r", "\n").split("\n") if l.strip()]
        return lines[-BENCH_LOG_LINES:]

    def latest_result(self, since=None):
        """(run name, summary) of the newest <time>-ui-quick run with a results.json (newer than `since`), or (None, None)."""
        best = None
        try:
            names = os.listdir(self.runs_dir)
        except OSError:
            return None, None
        for name in names:
            if not name.endswith("-" + BENCH_TAG) or name.startswith("."):
                continue
            path = os.path.join(self.runs_dir, name, "results.json")
            try:
                mt = os.path.getmtime(path)
            except OSError:
                continue
            if since is not None and mt < since - 1:
                continue
            if best is None or mt > best[0]:
                best = (mt, name, path)
        if best is None:
            return None, None
        try:
            with open(best[2], encoding="utf-8") as f:
                return best[1], bench_summary(json.load(f))
        except (OSError, ValueError):
            return best[1], None

    def status(self):
        with self.lock:
            self._poll_locked()
            now = self.clock()
            out = {"state": self.state, "suite": BENCH_SUITE, "available": os.path.isfile(self.bench_bin) and os.access(self.bench_bin, os.X_OK),
                   "elapsed_s": (round((self.ended or now) - self.started, 1) if self.started else None),
                   "exit_code": self.rc, "log": self._log_tail() if self.state != "idle" else []}
            state, since = self.state, self.started
        # done: this run's results; idle: the newest earlier run's (a reload shows the last one); running, failed or
        # stopped: none (a stopped or failed run wrote no results, and an older one must not pass for it)
        if state == "done":
            run, result = self.latest_result(since)
        elif state == "idle":
            run, result = self.latest_result(None)
        else:
            run, result = None, None
        out["run"], out["result"] = run, result
        return out


# --- the Metrics tab: GET /ui/api/metrics ------------------------------------------------------------------------------
# A ring of the last 10 minutes (METRICS_WINDOW_S / METRICS_INTERVAL_S samples, a fixed number), one sample every
# METRICS_INTERVAL_S from each copy's /metrics and the cards' xe sysfs / hwmon files. It is sampled ONLY while someone reads
# the route: a read starts one sampler thread, and that thread ends by itself METRICS_IDLE_S after the last read. With
# nobody watching there is no thread, no scrape and no sysfs read. Behind the key, like /ui/api/status; read-only.
METRICS_INTERVAL_S = 2.0
METRICS_WINDOW_S = 600.0
METRICS_IDLE_S = 30.0
METRICS_GAP_FACTOR = 3.0   # a sample more than 3 intervals after the one before starts a new line: no rate across a pause

# xe sysfs, relative to /sys/class/drm/cardN/device; world-readable (tools/bench/power.cpp reads the same clock file)
XE_ACT_FREQ = ("tile0/gt0/freq0/act_freq",)            # MHz now; 0 while the GT is idle
XE_MAX_FREQ = ("tile0/gt0/freq0/rp0_freq",)            # MHz, the hardware maximum
XE_IDLE_MS = ("tile0/gt0/gtidle/idle_residency_ms",)   # ms the GT has spent idle (C6), cumulative
XE_VRAM_TOTAL = ("tile0/physical_vram_size_bytes",)    # not present on every kernel (absent on octo's: its 12 cards have no such file): then null

_SINCE_RE = re.compile(r"[0-9]{1,18}")
_FDINFO_MEM = re.compile(r"drm-(resident|total)-(vram[0-9]+):\s*([0-9]+)\s*(B|KiB|MiB|GiB)?\s*$")
_FDINFO_UNIT = {None: 1, "B": 1, "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3}


def parse_since(query):
    """The `since` of a /ui/api/metrics query string (the page's newest sample number): 1-18 ASCII digits, else None.
    Nothing else in the query is read."""
    for part in (query or "").split("&"):
        k, _, v = part.partition("=")
        if k == "since" and _SINCE_RE.fullmatch(v):
            return int(v)
    return None


def _r(v, digits):
    """v rounded, as a finite float, or None (keeps NaN / Infinity and non-numbers out of the JSON)."""
    f = _finite(v)
    return None if f is None else round(f, digits)


def _first_num(dirname, rels):
    for rel in rels:
        v = _read_num(dirname, rel)
        if v is not None:
            return v
    return None


class DrmVram:
    """VRAM held on each card by this user's own programs, from the kernel's DRM fdinfo: /proc/<pid>/fdinfo/<fd> of every
    open /dev/dri file (drm-pdev, drm-client-id, drm-resident-vramN or else drm-total-vramN). No root: only this user's
    processes are readable, so programs of another account on the same card are not counted. One pass over /proc finds
    the open DRM files again every rescan_s seconds; between passes only those fdinfo files are read. Two descriptors of
    one DRM client (same drm-client-id) count once."""

    MAX_FILES = 4096

    def __init__(self, proc_root="/proc", rescan_s=30.0, uid=None):
        self.proc_root = proc_root
        self.rescan_s = float(rescan_s)
        self.uid = os.getuid() if uid is None else uid
        self.files = []
        self.scanned_at = None

    def _scan(self):
        try:
            pids = os.listdir(self.proc_root)
        except OSError:
            return None
        found = []
        for pid in pids:
            if not pid.isdigit():
                continue
            base = os.path.join(self.proc_root, pid)
            try:
                if os.stat(base).st_uid != self.uid:
                    continue
                fds = os.listdir(os.path.join(base, "fd"))
            except OSError:
                continue
            for fd in fds:
                try:
                    target = os.readlink(os.path.join(base, "fd", fd))
                except OSError:
                    continue
                if target.startswith("/dev/dri/"):
                    found.append(os.path.join(base, "fdinfo", fd))
                    if len(found) >= self.MAX_FILES:
                        return found
        return found

    def read(self, now):
        """{pci address: bytes}; {} when none of this user's programs has a card open; None when /proc cannot be read."""
        now = float(now)
        if self.scanned_at is None or now < self.scanned_at or now - self.scanned_at >= self.rescan_s:
            files = self._scan()
            if files is None:
                self.files, self.scanned_at = [], None
                return None
            self.files, self.scanned_at = files, now
        clients = {}
        for path in self.files:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read(65536)
            except OSError:
                continue   # the program closed it or ended since the last pass
            pdev, client, mem = None, None, {}
            for line in text.split("\n"):
                if line.startswith("drm-pdev:"):
                    pdev = line[len("drm-pdev:"):].strip()
                elif line.startswith("drm-client-id:"):
                    client = line[len("drm-client-id:"):].strip()
                else:
                    m = _FDINFO_MEM.match(line)
                    if m:
                        mem[(m.group(1), m.group(2))] = int(m.group(3)) * _FDINFO_UNIT[m.group(4)]
            if not pdev or not mem:
                continue
            used = 0
            for region in sorted({r for (_, r) in mem}):
                used += mem.get(("resident", region), mem.get(("total", region), 0))
            clients[(pdev, client if client else path)] = used
        out = {}
        for (pdev, _), used in clients.items():
            out[pdev] = out.get(pdev, 0) + used
        return out


class GpuLive:
    """Per-card readings between two calls of read(), for the Metrics tab: board power from the hwmon energy counter
    (read_gpu_hwmon, the launcher's reader, with its own counter state), busy % = the share of the interval the GT was
    not idle (gtidle idle_residency_ms), the actual clock (act_freq, MHz; 0 while idle), the package temperature and the
    VRAM this user's programs hold (DrmVram). The first read, and the first after a pause longer than max_gap_s, has no
    power and no busy %: there is no interval to measure them over."""

    def __init__(self, sysfs_root="/sys", proc_root="/proc"):
        self.sysfs_root = sysfs_root
        self.vram = DrmVram(proc_root) if proc_root else None
        self.tracker = MetricsTracker()
        self.idle = {}    # card -> (now, idle_residency_ms)
        self.last = None

    def read(self, now, max_gap_s=None):
        """(info, live): info = [{card, bdf, cap_w, max_freq_mhz, vram_total_gib}], live = [{card, power_w, busy_pct,
        freq_mhz, temp_c, vram_used_gib}], both in card order; ([], []) without xe cards or with sysfs_root empty."""
        now = float(now)
        if self.last is not None and (now <= self.last or (max_gap_s is not None and now - self.last > max_gap_s)):
            self.tracker, self.idle = MetricsTracker(), {}
        self.last = now
        if not self.sysfs_root:
            return [], []
        gpus = read_gpu_hwmon(self.sysfs_root, tracker=self.tracker, now=now)
        vram = self.vram.read(now) if (self.vram is not None and gpus) else None
        info, live = [], []
        for g in gpus:
            dev = os.path.join(self.sysfs_root, "class", "drm", "card%d" % g["card"], "device")
            idle_ms = _first_num(dev, XE_IDLE_MS)
            prev = self.idle.get(g["card"])
            busy = None
            if idle_ms is not None:
                self.idle[g["card"]] = (now, idle_ms)
                if prev is not None and now > prev[0] and idle_ms >= prev[1]:
                    busy = max(0.0, min(100.0, 100.0 * (1.0 - (idle_ms - prev[1]) / ((now - prev[0]) * 1000.0))))
            total = _first_num(dev, XE_VRAM_TOTAL)
            used = None
            if vram is not None and g["bdf"]:
                used = vram.get(g["bdf"], 0) / 1024.0 ** 3
            info.append({"card": g["card"], "bdf": g["bdf"], "cap_w": _r(g["cap_w"], 1),
                         "max_freq_mhz": _as_int(_r(_first_num(dev, XE_MAX_FREQ), 0)),
                         "vram_total_gib": _r(total / 1024.0 ** 3, 2) if total else None})
            live.append({"card": g["card"], "power_w": _r(g["power_w"], 1), "busy_pct": _r(busy, 1),
                         "freq_mhz": _as_int(_r(_first_num(dev, XE_ACT_FREQ), 0)), "temp_c": _r(g["temp_pkg_c"], 1),
                         "vram_used_gib": _r(used, 2)})
        return info, live


SPEC_DRAFTS_METRIC = "vllm:spec_decode_num_drafts_total"
SPEC_ACCEPTED_METRIC = "vllm:spec_decode_num_accepted_tokens_total"
STEPS_METRIC = "xenithium:engine_steps_total"
# the counters the tab shows as counters (totals since the copy started), name in the payload -> /metrics name
COUNTER_FIELDS = (("spill_saves", "xenithium:kv_spill_saves_total"),
                  ("spill_restores", "xenithium:kv_spill_restores_total"),
                  ("spill_index_moved", "xenithium:kv_spill_index_moved_total"),
                  ("preemptions", "vllm:num_preemptions_total"))
COPY_FIELDS = ("tps", "per_request_tps", "steps_ps", "spec_steps_ps", "tok_per_step", "running", "waiting", "slots",
               "kv_used_pct", "kv_used_tokens", "kv_pool_tokens") + tuple(k for k, _ in COUNTER_FIELDS)


class MetricsHistory:
    """The Metrics tab's ring buffer. source() -> (copies, port_waiting), copies = [(name, up, /metrics dict or None)]
    (the router passes its copies, scraping each up copy's /metrics). capacity = window_s / interval_s samples, fixed;
    the oldest drops out. Rates (tokens/s, steps/s, tokens per drafter step) are computed here, between a copy's two
    consecutive samples; a counter that went down (the copy restarted) or a pause (no sample for 3 intervals) gives no
    rate for that sample. Thread-safe; clock / wall are injectable for tests."""

    def __init__(self, source, sysfs_root="/sys", proc_root="/proc", interval_s=METRICS_INTERVAL_S,
                 window_s=METRICS_WINDOW_S, idle_s=METRICS_IDLE_S, clock=time.monotonic, wall=time.time):
        self.source = source
        self.interval_s = min(60.0, max(0.2, float(interval_s)))
        self.window_s = float(window_s)
        self.idle_s = min(3600.0, max(1.0, float(idle_s)))
        self.capacity = max(1, int(math.ceil(self.window_s / self.interval_s - 1e-9)))
        self.clock, self.wall = clock, wall
        self.gpu = GpuLive(sysfs_root, proc_root)
        self.ring = collections.deque(maxlen=self.capacity)
        self.seq = 0
        self.instance = os.urandom(4).hex()   # a new server process = a new instance: the page starts its charts again
        self.cards = []
        self.cv = threading.Condition()
        self.thread = None
        self.last_read = None
        self.last_t = None
        self.prev = {}                          # copy name -> (t, generation, drafts, accepted, steps)
        self.stop_event = threading.Event()
        self.threads_started = 0
        self._err_at = None

    # ---- sampling ----
    def _copy_entry(self, name, up, m, now, gap):
        e = {"name": str(name), "up": bool(up), "metrics_ok": isinstance(m, dict)}
        if not isinstance(m, dict):
            self.prev.pop(name, None)
            e.update(dict.fromkeys(COPY_FIELDS))
            return e
        cur = (now, _finite(m.get(GENERATION_METRIC)), _finite(m.get(SPEC_DRAFTS_METRIC)),
               _finite(m.get(SPEC_ACCEPTED_METRIC)), _finite(m.get(STEPS_METRIC)))
        prev = None if gap else self.prev.get(name)
        self.prev[name] = cur
        dt = (now - prev[0]) if prev is not None else 0.0

        def rate(i):
            if prev is None or dt <= 0 or cur[i] is None or prev[i] is None or cur[i] < prev[i]:
                return None
            return (cur[i] - prev[i]) / dt

        tps = rate(1)
        per_step = None
        if prev is not None and None not in (cur[2], cur[3], prev[2], prev[3]) and cur[2] > prev[2] and cur[3] >= prev[3]:
            per_step = 1.0 + (cur[3] - prev[3]) / (cur[2] - prev[2])   # xenithium-bench's "tokens per speculative step"
        running = _finite(m.get("vllm:num_requests_running"))
        perc = _finite(m.get("vllm:kv_cache_usage_perc"))
        e.update({
            "tps": _r(tps, 1),
            "per_request_tps": _r(tps / running, 1) if tps is not None and running else None,
            "steps_ps": _r(rate(4), 1),
            "spec_steps_ps": _r(rate(2), 2),
            "tok_per_step": _r(per_step, 2),
            "running": _as_int(m.get("vllm:num_requests_running")),
            "waiting": _as_int(m.get("vllm:num_requests_waiting")),
            "slots": _as_int(m.get("xenithium:request_slots")),
            "kv_used_pct": _r(perc * 100.0, 1) if perc is not None else None,
            "kv_used_tokens": _as_int(m.get("xenithium:kv_used_tokens")),
            "kv_pool_tokens": _as_int(m.get("xenithium:kv_pool_tokens")),
        })
        for key, metric in COUNTER_FIELDS:
            e[key] = _as_int(m.get(metric))
        return e

    def sample_once(self, now=None):
        """Take one sample now (the sampler thread calls this every interval; tests call it with an injected now)."""
        copies, port_waiting = self.source()
        now = self.clock() if now is None else float(now)
        wall = self.wall()
        max_gap = self.interval_s * METRICS_GAP_FACTOR
        gap = self.last_t is None or now <= self.last_t or now - self.last_t > max_gap
        info, cards = self.gpu.read(now, max_gap)
        names = set()
        out = []
        for name, up, m in copies or []:
            names.add(name)
            out.append(self._copy_entry(name, up, m, now, gap))
        for name in list(self.prev):
            if name not in names:
                del self.prev[name]
        sample = {"seq": 0, "t": round(now, 3), "wall": round(float(wall), 3), "gap": gap,
                  "port_waiting": _as_int(port_waiting), "copies": out, "cards": cards}
        with self.cv:
            self.seq += 1
            sample["seq"] = self.seq
            self.ring.append(sample)
            self.cards = info
            self.last_t = now
            self.cv.notify_all()
        return sample

    # ---- the lazy sampler thread ----
    def touch(self):
        """A reader is here: note the time and start the sampler thread if none runs."""
        with self.cv:
            self.last_read = self.clock()
            if self.thread is None and not self.stop_event.is_set():
                self.thread = threading.Thread(target=self._run, name="bline-ui-metrics", daemon=True)
                self.threads_started += 1
                self.thread.start()

    def _run(self):
        due = self.clock()
        while True:
            with self.cv:
                if self.stop_event.is_set() or self.last_read is None or self.clock() - self.last_read > self.idle_s:
                    self.thread = None          # nobody read for idle_s: end; the next read starts a new thread
                    return
            try:
                self.sample_once()
            except Exception as e:   # a failed sample is skipped; the exception type only, at most once a minute
                now = self.clock()
                if self._err_at is None or now - self._err_at >= 60.0:
                    self._err_at = now
                    sys.stderr.write("bline-ui: a metrics sample failed: %s\n" % type(e).__name__)
                    sys.stderr.flush()
            due += self.interval_s
            delay = due - self.clock()
            if delay < 0:            # fell behind (a slow scrape): no burst of samples to catch up
                due, delay = self.clock(), 0.0
            self.stop_event.wait(delay)

    def stop(self):
        self.stop_event.set()
        with self.cv:
            t = self.thread
        if t is not None:
            t.join(timeout=5)

    # ---- reading ----
    def _snapshot_locked(self, since):
        return {"schema_version": 1, "instance": self.instance, "interval_s": self.interval_s,
                "window_s": self.window_s, "capacity": self.capacity, "idle_stop_s": self.idle_s, "seq": self.seq,
                "sampling": self.thread is not None, "cards": [dict(c) for c in self.cards],
                "samples": [s for s in self.ring if since is None or s["seq"] > since]}

    def snapshot(self, since=None):
        with self.cv:
            return self._snapshot_locked(since)

    def read(self, since=None, wait_s=1.5):
        """What GET /ui/api/metrics answers: the samples after `since` (all without it). Keeps the sampler running; when
        it had stopped (or never ran) this waits up to wait_s for its first new sample."""
        self.touch()
        with self.cv:
            fresh = bool(self.ring) and self.clock() - self.ring[-1]["t"] <= self.interval_s * METRICS_GAP_FACTOR
            if not fresh:
                start, end = self.seq, self.clock() + wait_s
                while self.seq == start and not self.stop_event.is_set():
                    left = end - self.clock()
                    if left <= 0:
                        break
                    self.cv.wait(left)
            return self._snapshot_locked(since)
