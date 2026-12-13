#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#
# Offline UI test suite for B-Line UX-2. Five sections, each runnable alone:
#   lib      - scripts/bline_ui_lib.py units: prometheus parsing, power, tracker,
#              hwmon reader (fake sysfs), payload builder, loaders, security headers.
#   router   - bline-router.py UI routes: /ui shell + headers, /ui/api/status auth +
#              payload, passthrough, stickiness, 401/404/411/413/429/502/503 paths.
#   single   - bline-ui.py single-copy mode: mode "single" status, passthrough, guards.
#   backend  - tests/install/fake-backend.py contract: auth matrix, SSE, metrics, dies.
#   auditor  - static audit of scripts/ui/index.html: no external URLs, no script src,
#              no eval, storage keys, viewport, END_* fetch roots, credit footer.
#   bench    - the Benchmark tab's /ui/api/bench over a stand-in xenithium-bench: the key rules, start / stop /
#              status, one run at a time, the key only in the benchmark's environment and never in what the page
#              sees, the results whitelist, the router and the single-copy UI, --no-ui.
#   metrics  - the Metrics tab: /ui/api/metrics (key, headers, read-only, since=, --no-ui, router and single-copy UI),
#              the ring (rates, gaps, a fixed size and its memory), the lazy sampler (no thread or scrape with nobody
#              watching, measured on the router process), the xe sysfs and DRM fdinfo readers, and the page's code.
#   itlres   - tests/install/test-itl-resolution.py: 200,000 simulated ITL gaps around 27 ms, bucketed with the old
#              and the new kBoundsItl, p50 / p90 / p99 via bline_ui_lib.hist_quantile within 3 % of the exact
#              quantiles (the old coarse layout fails that bar, the new 1 ms layout passes). Offline, fixed seed.
# Host-only (no GPU needed), stdlib-only, no real keys (fake constant only).
#   python3 -I tests/install/test-ui.py [WORKDIR] [--section NAME]...
import argparse
import builtins
import http.client
import importlib.util
import json
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time

sys.dont_write_bytecode = True   # no scripts/__pycache__ left in the tree

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "..", "scripts")
ROUTER = os.path.join(SCRIPTS, "bline-router.py")
BLINE_UI = os.path.join(SCRIPTS, "bline-ui.py")
FAKE = os.path.join(HERE, "fake-backend.py")
INDEX = os.path.join(SCRIPTS, "ui", "index.html")
UI_DIR = os.path.join(SCRIPTS, "ui")
THEME_JS = os.path.join(UI_DIR, "theme.js")
APP_JS = os.path.join(UI_DIR, "app.js")
AGENT_JS = os.path.join(UI_DIR, "agent.js")
AGENT_WEB_JS = os.path.join(UI_DIR, "agent-web.js")
CHAT_JS = os.path.join(UI_DIR, "chat.js")
KEY = "bline-testkey-0123456789"          # fake constant, never a real key
SECTIONS = ["lib", "chat", "router", "single", "backend", "auditor", "bench", "metrics", "latency", "ux", "itlres", "c643"]

_spec = importlib.util.spec_from_file_location("bline_ui_lib", os.path.join(SCRIPTS, "bline_ui_lib.py"))
LIB = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(LIB)

_cspec = importlib.util.spec_from_file_location("bline_chat_store", os.path.join(SCRIPTS, "bline_chat_store.py"))
CHAT_STORE = importlib.util.module_from_spec(_cspec)
_cspec.loader.exec_module(CHAT_STORE)

procs, results = [], []


def check(section, name, cond, detail=""):
    results.append((section + ": " + name, bool(cond)))
    print(("PASS  " if cond else "FAIL  ") + section + "  " + name + ((" -- " + str(detail)) if detail and not cond else ""))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def spawn(cmd, errpath=None):
    err = open(errpath, "w") if errpath else subprocess.DEVNULL
    p = subprocess.Popen([sys.executable, "-I", "-B"] + cmd, stdout=subprocess.DEVNULL, stderr=err)
    procs.append(p)
    return p


def wait_tcp(port, t=10.0):
    end = time.time() + t
    while time.time() < end:
        s = socket.socket()
        s.settimeout(0.5)
        try:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                s.close()
                return True
        except OSError:
            pass
        finally:
            try:
                s.close()
            except OSError:
                pass
        time.sleep(0.05)
    return False


def wait_line(path, t=5.0):
    end = time.time() + t
    while time.time() < end:
        try:
            s = open(path).read()
            if s.strip():
                return s
        except OSError:
            pass
        time.sleep(0.05)
    return ""


def poll(fn, timeout=10.0, every=0.15):
    end = time.time() + timeout
    v = fn()
    while not v and time.time() < end:
        time.sleep(every)
        v = fn()
    return v or None


def fake(name="fake", extra=(), key=True, errpath=None):
    port = free_port()
    cmd = [FAKE, "--port", str(port), "--name", name] + (["--key-file", KEYFILE] if key else [])
    p = spawn(cmd + list(extra), errpath=errpath)
    if not wait_tcp(port):
        raise RuntimeError("fake backend did not start")
    return port, p


def start_router(ports, extra=(), errpath=None):
    rp = free_port()
    cmd = [ROUTER, "--listen", "127.0.0.1:%d" % rp, "--key-file", KEYFILE,
           "--health-interval", "0.5", "--health-fails", "1"]
    for p in ports:
        cmd += ["--backend", "http://127.0.0.1:%d" % p]
    proc = spawn(cmd + list(extra), errpath=errpath)
    if not wait_tcp(rp):
        raise RuntimeError("router did not start")
    return rp, proc


def start_ui(backend_url, extra=(), errpath=None):
    up = free_port()
    cmd = [BLINE_UI, "--listen", "127.0.0.1:%d" % up, "--backend", backend_url,
           "--health-interval", "0.5", "--health-fails", "1"]
    proc = spawn(cmd + list(extra), errpath=errpath)
    if not wait_tcp(up):
        raise RuntimeError("bline-ui did not start")
    return up, proc


def req(port, method="GET", path="/", key=None, body=None, headers=None, timeout=30):
    h = dict(headers or {})
    if key is not None:
        h["Authorization"] = "Bearer " + key
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.request(method, path, body=body, headers=h or {})
        r = c.getresponse()
        data = r.read()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, data
    finally:
        c.close()


def chat(port, user, key=KEY, stream=False, model="qwen4-35b-a3b", extra=None, timeout=30):
    d = {"model": model, "messages": [{"role": "user", "content": user}], "stream": stream}
    if extra:
        d.update(extra)
    return req(port, "POST", "/v1/chat/completions", key=key, body=json.dumps(d).encode(),
               headers={"Content-Type": "application/json"}, timeout=timeout)


def sse(port, payload, key=KEY, timeout=30):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    h = {"Content-Type": "application/json"}
    if key is not None:
        h["Authorization"] = "Bearer " + key
    t0 = time.time()
    c.request("POST", "/v1/chat/completions", body=json.dumps(payload).encode(), headers=h)
    r = c.getresponse()
    hdrs = {k.lower(): v for k, v in r.getheaders()}
    status = r.status
    lines, first = [], None
    while True:
        ln = r.fp.readline()
        # a keep-alive server ends the body with the zero-size chunk and never
        # sends EOF, so stop at the terminator instead of waiting for the close
        if not ln or ln in (b"0\r\n", b"0\r\n\r\n"):
            break
        if ln.startswith(b"data: "):
            if first is None:
                first = time.time() - t0
            lines.append(ln.strip().decode())
    total = time.time() - t0
    c.close()
    return status, hdrs, lines, first, total


def raw_send(port, payload, t=5):
    s = socket.create_connection(("127.0.0.1", port), timeout=t)
    s.settimeout(t)
    buf = b""
    try:
        s.sendall(payload)
        try:
            while True:
                b = s.recv(65536)
                if not b:
                    break
                buf += b
                # return as soon as the whole declared body arrived; a keep-alive
                # server that stays open must not make us sit on the timeout
                head, sep, rest = buf.partition(b"\r\n\r\n")
                if sep:
                    cl = None
                    for ln in head.split(b"\r\n")[1:]:
                        k, _, v = ln.partition(b": ")
                        if k.lower() == b"content-length":
                            cl = int(v)
                            break
                    if cl is not None and len(rest) >= cl:
                        break
        except socket.timeout:
            pass
    finally:
        s.close()
    return buf


def parse_http(raw):
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = int(lines[0].split(b" ")[1])
    hdrs = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(b": ")
        hdrs[k.decode().lower()] = v.decode()
    return status, hdrs, body


def one_shot_server(status_line):
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def run():
        try:
            c, _ = srv.accept()
            try:
                c.recv(65536)
                c.sendall(("HTTP/1.1 %s\r\nContent-Length: 2\r\nConnection: close\r\n\r\nhi" % status_line).encode())
            finally:
                c.close()
        except OSError:
            pass
        finally:
            srv.close()

    threading.Thread(target=run, daemon=True).start()
    return port


def run_guard(script, args, timeout=10):
    try:
        r = subprocess.run([sys.executable, "-I", "-B", script] + args, capture_output=True, timeout=timeout)
        return r.returncode, r.stderr.decode(errors="replace")
    except subprocess.TimeoutExpired:
        return None, "timeout"


def kill_mark(mark):
    for p in procs[mark:]:
        try:
            p.kill()
        except Exception:
            pass
    for p in procs[mark:]:
        try:
            p.wait(timeout=5)
        except Exception:
            pass
    del procs[mark:]


# ---------------------------------------------------------------- section: lib
def make_fake_sysfs(root):
    drm = os.path.join(root, "class", "drm")
    os.makedirs(drm)

    def card(n, bdf=None, name="xe", temps=(), energy=(), cap=None, fan=None, skip_device=False):
        cdir = os.path.join(drm, "card%d" % n)
        os.makedirs(cdir)
        if skip_device:
            return
        pci = os.path.join(root, "pci", bdf)
        hw = os.path.join(pci, "hwmon", "hwmon0")
        os.makedirs(hw)
        os.symlink(pci, os.path.join(cdir, "device"))
        with open(os.path.join(hw, "name"), "w") as f:
            f.write(name + "\n")
        for fn_, v in list(temps) + list(energy):
            with open(os.path.join(hw, fn_), "w") as f:
                f.write(v + "\n")
        if cap is not None:
            with open(os.path.join(hw, "power1_cap"), "w") as f:
                f.write(cap + "\n")
        if fan is not None:
            with open(os.path.join(hw, "fan1_input"), "w") as f:
                f.write(fan + "\n")
        return hw

    return card


def sec_lib(work):
    S = "lib"
    # --- parse_prometheus ---
    check(S, "parse: None -> {}", LIB.parse_prometheus(None) == {})
    check(S, "parse: empty -> {}", LIB.parse_prometheus("") == {})
    check(S, "parse: comments and blanks skipped",
          LIB.parse_prometheus("# HELP m h\n# TYPE m gauge\n\nm 2.5\n") == {"m": 2.5})
    check(S, "parse: label variants summed",
          LIB.parse_prometheus('m{a="x"} 2.5\nm{a="y"} 0.5\n') == {"m": 3.0})
    check(S, "parse: space inside quoted label",
          LIB.parse_prometheus('m{a="x y"} 7') == {"m": 7.0})
    check(S, "parse: numeric prefix of value", LIB.parse_prometheus("m 42abc") == {"m": 42.0})
    check(S, "parse: signed exponent", LIB.parse_prometheus("m -1.5e2") == {"m": -150.0})
    check(S, "parse: inf accepted", LIB.parse_prometheus("m inf") == {"m": float("inf")})
    check(S, "parse: lines without a usable value skipped", LIB.parse_prometheus("m\nm2 abc\n") == {})
    check(S, "parse: real vllm exposition line",
          LIB.parse_prometheus('# HELP vllm:generation_tokens_total t\n# TYPE vllm:generation_tokens_total counter\n'
                               'vllm:generation_tokens_total{model_name="qwen4-35b-a3b"} 4196.5\n')
          == {"vllm:generation_tokens_total": 4196.5})

    # --- power_between ---
    check(S, "power: 1 J in 1 s = 1 W", LIB.power_between(0, 1_000_000, 1.0) == 1.0)
    check(S, "power: delta over secs", LIB.power_between(100_000_000, 400_000_000, 2.0) == 150.0)
    check(S, "power: zero delta = 0 W", LIB.power_between(500, 500, 3.0) == 0.0)
    check(S, "power: secs <= 0 -> -1", LIB.power_between(0, 1000, 0.0) == -1.0 and LIB.power_between(0, 1000, -1.0) == -1.0)
    check(S, "power: counter decrease -> -1", LIB.power_between(1000, 500, 1.0) == -1.0)

    # --- MetricsTracker (injected timestamps only, no sleeps) ---
    G = LIB.GENERATION_METRIC
    tr = LIB.MetricsTracker()
    check(S, "tracker: unknown copy -> 0.0", tr.decode_tps("nope") == 0.0 and tr.peak_tps("nope") == 0.0 and tr.total_decode_tps() == 0.0)
    check(S, "tracker: single sample -> 0.0", tr.update("c1", {G: 100.0}, 0.0) == 0.0 and tr.decode_tps("c1") == 0.0)
    check(S, "tracker: two samples -> delta/dt", tr.update("c1", {G: 400.0}, 1.0) == 300.0 and tr.decode_tps("c1") == 300.0)
    check(S, "tracker: total sums copies", tr.update("c2", {G: 50.0}, 0.0) == 0.0 and tr.total_decode_tps() == 300.0)
    check(S, "tracker: peak retained across reset",
          tr.update("c1", {G: 1300.0}, 2.0) == 600.0 and tr.update("c1", {G: 5.0}, 3.0) == 0.0
          and tr.peak_tps("c1") == 600.0 and tr.decode_tps("c1") == 0.0)
    tr2 = LIB.MetricsTracker(window_s=6.0)
    tr2.update("c", {G: 0.0}, 0.0)
    check(S, "tracker: sample at exactly window_s kept", tr2.update("c", {G: 600.0}, 6.0) == 100.0)
    check(S, "tracker: window expiry -> 0.0 then recovery",
          tr2.update("c", {G: 1200.0}, 12.5) == 0.0 and tr2.update("c", {G: 1800.0}, 13.0) == 1200.0)
    tr3 = LIB.MetricsTracker()
    tr3.update("d", {G: 1.0}, 5.0)
    check(S, "tracker: dt == 0 -> 0.0", tr3.update("d", {G: 2.0}, 5.0) == 0.0)
    tr4 = LIB.MetricsTracker()
    tr4.update("e", {"other": 1.0}, 0.0)
    check(S, "tracker: missing counter -> 0.0", tr4.update("e", {"other": 2.0}, 1.0) == 0.0)
    check(S, "tracker: metrics None -> 0.0", tr4.update("e", None, 2.0) == 0.0)

    # --- gpu_power ---
    trp = LIB.MetricsTracker()
    check(S, "gpu_power: first sample -> None", trp.gpu_power(0, 1000, 100.0) is None)
    check(S, "gpu_power: 400 J over 2 s -> 200 W", trp.gpu_power(0, 400_001_000, 102.0) == 200.0)
    check(S, "gpu_power: counter decrease -> None (stored)", trp.gpu_power(0, 5, 104.0) is None)
    check(S, "gpu_power: recovery after decrease", trp.gpu_power(0, 1_000_005, 106.0) == 0.5)

    # --- read_gpu_hwmon on a fake sysfs tree ---
    root = os.path.join(work, "fake-sysfs")
    card = make_fake_sysfs(root)
    card(0, bdf="0000:03:00.0",
         temps=[("temp1_label", "pkg"), ("temp1_input", "45000"),
                ("temp2_label", "vram"), ("temp2_input", "52000"),
                ("temp3_label", "other"), ("temp3_input", "60000"),
                ("temp4_label", "pkg")],                      # no temp4_input -> skipped
         energy=[("energy1_label", "card"), ("energy1_input", "12345678")],
         cap="250000000", fan="1234")
    hw5 = os.path.join(root, "pci", "0000:05:00.0", "hwmon")
    os.makedirs(os.path.join(hw5, "hwmon0"))
    with open(os.path.join(hw5, "hwmon0", "name"), "w") as f:
        f.write("i915\n")
    os.makedirs(os.path.join(hw5, "hwmon1"))
    with open(os.path.join(hw5, "hwmon1", "name"), "w") as f:
        f.write("xe\n")
    for fn_, v in [("temp1_label", "pkg"), ("temp1_input", "30000"),
                   ("energy1_label", "other"), ("energy1_input", "500000000"),
                   ("energy2_label", "card"), ("energy2_input", "1000000")]:
        with open(os.path.join(hw5, "hwmon1", fn_), "w") as f:
            f.write(v + "\n")
    os.symlink(os.path.join(root, "pci", "0000:05:00.0"), os.path.join(root, "class", "drm", "card5", "device")) \
        if os.path.isdir(os.path.join(root, "class", "drm", "card5")) else None
    if not os.path.lexists(os.path.join(root, "class", "drm", "card5")):
        os.makedirs(os.path.join(root, "class", "drm", "card5"))
        os.symlink(os.path.join(root, "pci", "0000:05:00.0"), os.path.join(root, "class", "drm", "card5", "device"))
    card(6, bdf="0000:06:00.0")                                # xe, nothing readable -> all None
    card(7, bdf="0000:07:00.0", temps=[("temp1_label", "pkg"), ("temp1_input", "11000")],
         cap=None, fan=None)
    # hwmon0 (i915) then hwmon1 (xe) for card5 is handled above; add first-xe-wins via card7 hwmon order
    hw7 = os.path.join(root, "pci", "0000:07:00.0", "hwmon", "hwmon1")
    os.makedirs(hw7)
    with open(os.path.join(hw7, "name"), "w") as f:
        f.write("xe\n")
    with open(os.path.join(hw7, "temp1_label"), "w") as f:
        f.write("pkg\n")
    with open(os.path.join(hw7, "temp1_input"), "w") as f:
        f.write("99000\n")
    for noise in ("card0-DP-1", "renderD128", "card"):
        os.makedirs(os.path.join(root, "class", "drm", noise), exist_ok=True)
    card(8, skip_device=True)                                   # no device dir -> skipped
    card(9, bdf="0000:09:00.0", name="i915")                    # non-xe driver -> skipped

    tr_a = LIB.MetricsTracker()
    gpus = LIB.read_gpu_hwmon(root, tracker=tr_a, now=0.0)
    check(S, "hwmon: only xe cards, sorted by int card number",
          [g["card"] for g in gpus] == [0, 5, 6, 7], [g["card"] for g in gpus])
    check(S, "hwmon: card0 exact 7-key dict (temps, cap, fan, bdf int card)",
          gpus and gpus[0] == {"card": 0, "bdf": "0000:03:00.0", "temp_pkg_c": 45.0, "temp_vram_c": 52.0,
                               "power_w": None, "cap_w": 250.0, "fan_rpm": 1234}, gpus[0] if gpus else None)
    check(S, "hwmon: card5 skips i915 hwmon0, uses xe hwmon1, energy2 (not energy1 'other')",
          len(gpus) > 1 and gpus[1] == {"card": 5, "bdf": "0000:05:00.0", "temp_pkg_c": 30.0, "temp_vram_c": None,
                                        "power_w": None, "cap_w": None, "fan_rpm": None}, gpus[1] if len(gpus) > 1 else None)
    check(S, "hwmon: card6 all None", len(gpus) > 2 and gpus[2]["temp_pkg_c"] is None and gpus[2]["power_w"] is None
          and gpus[2]["cap_w"] is None and gpus[2]["fan_rpm"] is None)
    check(S, "hwmon: first xe hwmon wins (card7 = 11 C, not 99 C)",
          len(gpus) > 3 and gpus[3]["temp_pkg_c"] == 11.0, gpus[3] if len(gpus) > 3 else None)
    check(S, "hwmon: no tracker -> power_w None everywhere",
          all(g["power_w"] is None for g in LIB.read_gpu_hwmon(root)))
    e2 = os.path.join(hw5, "hwmon1", "energy2_input")
    with open(e2, "w") as f:
        f.write("2000000\n")
    gpus2 = LIB.read_gpu_hwmon(root, tracker=tr_a, now=1.0)
    check(S, "hwmon: power_w = energy delta / secs on second poll",
          gpus2[1]["power_w"] == 1.0 and gpus2[0]["power_w"] == 0.0, [g["power_w"] for g in gpus2])
    check(S, "hwmon: missing sysfs root -> []", LIB.read_gpu_hwmon(os.path.join(work, "no-such-sys")) == [])

    # --- scrape_copy_metrics against a live fake ---
    fp, _ = fake("libfake")
    ok, metrics = LIB.scrape_copy_metrics("127.0.0.1", fp)
    check(S, "scrape: live fake -> True + generation counter",
          ok and LIB.GENERATION_METRIC in metrics and metrics[LIB.GENERATION_METRIC] > 4096, metrics)
    ok2, m2 = LIB.scrape_copy_metrics("127.0.0.1", free_port(), timeout=0.5)
    check(S, "scrape: dead port -> (False, {})", (ok2, m2) == (False, {}))
    ok3, m3 = LIB.scrape_copy_metrics("127.0.0.1", "abc")
    check(S, "scrape: bad port value -> (False, {})", (ok3, m3) == (False, {}))
    sp = one_shot_server("500 Internal Server Error")
    ok4, m4 = LIB.scrape_copy_metrics("127.0.0.1", sp)
    check(S, "scrape: non-200 -> (False, {})", (ok4, m4) == (False, {}))

    # --- build_status_payload: exact-dict unit cases ---
    full = {
        "name": "copy1", "url": "http://127.0.0.1:9", "up": True, "inflight": 2.0, "served": 7,
        "last_error": "", "metrics": {
            "vllm:num_requests_running": 3.0, "vllm:num_requests_waiting": 0.0,
            "xenithium:request_slots": 8.0, "vllm:kv_cache_usage_perc": 0.42,
            "xenithium:kv_used_tokens": 1024.0, "xenithium:kv_pool_tokens": 1048576.0,
            "vllm:prefix_cache_hits_total": 4.0, "vllm:prefix_cache_queries_total": 10.0,
            "vllm:prompt_tokens_total": 32.0, LIB.GENERATION_METRIC: 4128.0,
            "process_resident_memory_bytes": 2 * 1024.0 ** 3}}
    p = LIB.build_status_payload("router", "http://127.0.0.1:8000/v1", "/k", [full], 0.0, tracker=None, sysfs_root="")
    check(S, "payload: exact top-level key set",
          set(p) == {"schema_version", "mode", "credit", "api_base_url", "key_file_path", "waiting",
                     "total_decode_tps", "copies", "gpus"}, sorted(p))
    check(S, "payload: full copy dict exact",
          p["copies"] == [{"name": "copy1", "url": "http://127.0.0.1:9", "up": True, "inflight": 2, "served": 7,
                           "last_error": "", "metrics_ok": True, "running": 3, "waiting": 0, "slots": 8,
                           "decode_tps": None, "kv_used_perc": 0.42, "kv_used_tokens": 1024, "kv_pool_tokens": 1048576,
                           "prefix_hit_rate": 0.4, "prompt_tokens_total": 32, "generation_tokens_total": 4128,
                           "rss_gib": 2.0}], p["copies"])
    check(S, "payload: top scalars (schema 1, credit, waiting int 0, no tracker/gpus)",
          p["schema_version"] == 1 and p["mode"] == "router"
          and p["credit"] == "B-Line, built on Niluthon's Xenithium"
          and p["api_base_url"] == "http://127.0.0.1:8000/v1" and p["key_file_path"] == "/k"
          and p["waiting"] == 0 and p["total_decode_tps"] is None and p["gpus"] == [], p)
    deg = [
        {"name": "a", "url": "u", "up": False, "inflight": 0, "served": 0, "last_error": "boom", "metrics": None},
        {"name": "b", "url": "u", "up": True, "inflight": 0, "served": 0, "last_error": "", "metrics": {}},
        {"name": "c", "url": "u", "up": True, "inflight": 0, "served": 0, "last_error": "",
         "metrics": {"vllm:num_requests_running": float("nan"), "vllm:prompt_tokens_total": "garbage"}},
    ]
    pd = LIB.build_status_payload("single", "http://x/v1", None, deg, None, tracker=None, sysfs_root="")
    a, b, c = pd["copies"]
    check(S, "payload: metrics None -> metrics_ok False, all metric fields None",
          a["metrics_ok"] is False and a["running"] is None and a["generation_tokens_total"] is None
          and a["kv_used_perc"] is None and a["rss_gib"] is None and a["prefix_hit_rate"] is None)
    check(S, "payload: metrics {} -> metrics_ok True, fields None",
          b["metrics_ok"] is True and b["running"] is None and b["waiting"] is None)
    check(S, "payload: nan and non-numeric -> None via _as_int",
          c["running"] is None and c["prompt_tokens_total"] is None)
    check(S, "payload: waiting None passthrough, copies None -> []",
          pd["waiting"] is None and LIB.build_status_payload("single", "u", None, None, None, None, "")["copies"] == [])

    # --- loaders ---
    html = LIB.load_ui_html(INDEX)
    check(S, "load_ui_html: bytes with <html>", isinstance(html, bytes) and b"<html" in html.lower())
    try:
        LIB.load_ui_html(os.path.join(work, "no-such-ui.html"))
        check(S, "load_ui_html: missing path raises OSError", False)
    except OSError:
        check(S, "load_ui_html: missing path raises OSError", True)
    m = LIB.load_sibling("bline-router")
    check(S, "load_sibling('bline-router'): has Backend/Pool/make_handler",
          m is not None and all(hasattr(m, a) for a in ("Backend", "Pool", "make_handler")))
    check(S, "load_sibling(missing) -> None", LIB.load_sibling("no-such-module-xyz-123") is None)

    # --- security headers and constants ---
    check(S, "CSP exact string (split-asset, script-src 'self', no 'unsafe-inline' scripts)",
          LIB.CSP == "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                     "connect-src 'self'; img-src 'self' data: blob:; frame-ancestors 'none'; "
                     "base-uri 'none'; form-action 'none'", LIB.CSP)
    check(S, "UI_SECURITY_HEADERS exact",
          LIB.UI_SECURITY_HEADERS == {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                      "Content-Security-Policy": LIB.CSP})
    check(S, "UI_ASSET_ALLOWLIST fixed tuple",
          LIB.UI_ASSET_ALLOWLIST == ("theme.js", "app.js", "chat.js", "agent.js", "agent-web.js"),
          LIB.UI_ASSET_ALLOWLIST)
    check(S, "load_ui_asset loads allow-listed assets and rejects traversal/unknown",
          b"bline_theme" in LIB.load_ui_asset(INDEX, "theme.js")
          and b"BLineCore" in LIB.load_ui_asset(INDEX, "app.js")
          and b"END_CHATS" in LIB.load_ui_asset(INDEX, "chat.js"))
    for bad_asset in ("../bline-router.py", "index.html", "evil.js", "", "theme.js/x"):
        try:
            LIB.load_ui_asset(INDEX, bad_asset)
            check(S, "load_ui_asset rejects %r" % bad_asset, False)
        except OSError:
            check(S, "load_ui_asset rejects %r" % bad_asset, True)
    sym_ui = os.path.join(work, "sym-ui")
    os.makedirs(sym_ui, exist_ok=True)
    open(os.path.join(sym_ui, "index.html"), "w").write("<html></html>")
    outside_f = os.path.join(work, "outside-secret.txt")
    open(outside_f, "w").write("TOPSECRET")
    os.symlink(outside_f, os.path.join(sym_ui, "theme.js"))
    try:
        LIB.load_ui_asset(os.path.join(sym_ui, "index.html"), "theme.js")
        check(S, "load_ui_asset rejects symlinked asset (O_NOFOLLOW)", False)
    except OSError:
        check(S, "load_ui_asset rejects symlinked asset (O_NOFOLLOW)", True)
    check(S, "is_loopback_host distinguishes loopback vs network binds",
          LIB.is_loopback_host("127.0.0.1") and LIB.is_loopback_host("localhost") and LIB.is_loopback_host("::1")
          and LIB.is_loopback_host("127.0.0.2")
          and not LIB.is_loopback_host("0.0.0.0") and not LIB.is_loopback_host("192.168.1.5")
          and not LIB.is_loopback_host("10.0.0.1") and not LIB.is_loopback_host(""))
    # --- media magic-byte sniffer & security headers (Task 2) ---
    sample_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 16
    sample_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00"
    sample_webp = b"RIFF\x18\x00\x00\x00WEBPVP8 " + b"\x00" * 16
    sample_webp_l = b"RIFF\x18\x00\x00\x00WEBPVP8L" + b"\x00" * 16
    check(S, "sniff_image_bytes accepts valid PNG, JPEG, WebP (VP8/VP8L)",
          LIB.sniff_image_bytes(sample_png) == ("image/png", "png")
          and LIB.sniff_image_bytes(sample_jpg) == ("image/jpeg", "jpg")
          and LIB.sniff_image_bytes(sample_webp) == ("image/webp", "webp")
          and LIB.sniff_image_bytes(sample_webp_l) == ("image/webp", "webp"))
    bad_media = [
        b"", b"short", b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
        b"<!DOCTYPE html><html><body>hi</body></html>",
        b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!",
        b"BM" + b"\x00" * 30,
        b"\x89PNG\r\n\x1a\n" + b"\x00" * 20,          # missing IHDR chunk
        b"\xff\xd8\xff\x00" + b"\x00" * 20,          # invalid 0x00 marker
        b"RIFF\x18\x00\x00\x00WAVEfmt " + b"\x00" * 16,  # WAV not WebP
    ]
    check(S, "sniff_image_bytes rejects SVG, HTML, GIF, BMP, WAV, truncated/bad headers",
          all(LIB.sniff_image_bytes(x) is None for x in bad_media))
    good_sha = "a" * 64 + ".png"
    mh_good = LIB.media_security_headers(good_sha)
    mh_bad = LIB.media_security_headers("../evil.png")
    check(S, "media_security_headers keeps exact CSP/nosniff/no-store + CORP + safe Content-Disposition",
          mh_good["Content-Security-Policy"] == LIB.CSP
          and mh_good["Cache-Control"] == "no-store"
          and mh_good["X-Content-Type-Options"] == "nosniff"
          and mh_good["Cross-Origin-Resource-Policy"] == "same-origin"
          and mh_good.get("Content-Disposition") == 'inline; filename="%s"' % good_sha
          and "Content-Disposition" not in mh_bad)
    check(S, "media limit constants match design (6 MiB image, 512 KiB text, 4 images/msg)",
          LIB.MAX_IMAGE_BYTES == 6 * 1024 * 1024
          and LIB.MAX_TEXT_ATTACHMENT_BYTES == 512 * 1024
          and LIB.MAX_IMAGES_PER_MSG == 4)
    check(S, "constants", LIB.WINDOW_S == 6.0 and LIB.GENERATION_METRIC == "vllm:generation_tokens_total")


# ---------------------------------------------------------------- section: chat
def sec_chat(work):
    S = "chat"
    import stat

    # === 1. SECURITY CASES FIRST: path traversal, symlink escapes, FIFOs, size limits, auth, storage isolation ===
    bad_ids = [
        "", ".", "..", "../api-key", "../../etc/passwd", "a/b", "a\\b", "foo%2fbar",
        "foo\x00bar", ".hidden", "-leading-dash", "space id", "conflicts", "media",
        "presets", "x" * 65, "CONFLICTS",
    ]
    check(S, "sec: is_valid_id rejects traversal, control bytes, reserved names, overlong IDs",
          all(not CHAT_STORE.is_valid_id(x) for x in bad_ids), [x for x in bad_ids if CHAT_STORE.is_valid_id(x)])
    check(S, "sec: is_valid_id accepts clean IDs; is_valid_media_filename accepts sha256.ext only",
          CHAT_STORE.is_valid_id("c-1700000000-abcd1234") and CHAT_STORE.is_valid_id("chat_1")
          and CHAT_STORE.is_valid_media_filename("a" * 64 + ".png")
          and not CHAT_STORE.is_valid_media_filename("a" * 64 + ".svg")
          and not CHAT_STORE.is_valid_media_filename("../" + "a" * 64 + ".png"))

    # Symlinked chats/ directory -> fail closed (StoreSecurityError)
    outside = os.path.join(work, "chat-outside")
    os.makedirs(outside, exist_ok=True)
    secret_file = os.path.join(outside, "secret.json")
    open(secret_file, "w").write('{"id":"secret","title":"OUTSIDE"}')

    sym_home_chats = os.path.join(work, "home-sym-chats")
    os.makedirs(sym_home_chats, exist_ok=True)
    os.symlink(outside, os.path.join(sym_home_chats, "chats"))
    st_sym_dir = CHAT_STORE.ChatStore(sym_home_chats, api_key=KEY)
    sym_dir_blocked = True
    for fn in (
        lambda: st_sym_dir.list_chats(),
        lambda: st_sym_dir.get_chat("secret"),
        lambda: st_sym_dir.create_chat({"id": "new1", "title": "x", "messages": []}),
        lambda: st_sym_dir.put_chat("secret", {"title": "pwn", "messages": []}),
        lambda: st_sym_dir.delete_chat("secret"),
    ):
        try:
            fn()
            sym_dir_blocked = False
        except CHAT_STORE.StoreSecurityError:
            pass
    check(S, "sec: symlinked chats/ dir fails closed on list/get/create/put/delete; outside file untouched",
          sym_dir_blocked and open(secret_file).read() == '{"id":"secret","title":"OUTSIDE"}')

    # Symlinked BLINE_HOME itself -> fail closed
    sym_home = os.path.join(work, "home-is-symlink")
    os.symlink(outside, sym_home)
    try:
        CHAT_STORE.ChatStore(sym_home).create_chat({"title": "x", "messages": []})
        check(S, "sec: symlinked $BLINE_HOME fails closed", False)
    except CHAT_STORE.StoreSecurityError:
        check(S, "sec: symlinked $BLINE_HOME fails closed", True)

    # Symlinked chat file, symlinked presets.json, and FIFO inside chats/
    jail_home = os.path.join(work, "home-jail")
    os.makedirs(os.path.join(jail_home, "chats"), mode=0o700, exist_ok=True)
    os.symlink(secret_file, os.path.join(jail_home, "chats", "evil.json"))
    os.symlink(secret_file, os.path.join(jail_home, "presets.json"))
    fifo_path = os.path.join(jail_home, "chats", "fifo1.json")
    os.mkfifo(fifo_path)
    st_jail = CHAT_STORE.ChatStore(jail_home, api_key=KEY)

    evil_blocked = True
    for fn in (
        lambda: st_jail.get_chat("evil"),
        lambda: st_jail.create_chat({"id": "evil", "title": "overwrite", "messages": []}),
        lambda: st_jail.put_chat("evil", {"title": "overwrite", "messages": []}),
        lambda: st_jail.delete_chat("evil"),
        lambda: st_jail.get_chat("fifo1"),
        lambda: st_jail.put_chat("fifo1", {"title": "x", "messages": []}),
        lambda: st_jail.delete_chat("fifo1"),
        lambda: st_jail.get_presets(),
        lambda: st_jail.put_presets({"presets": [{"id": "p1", "name": "P1", "system_prompt": "hi"}]}),
    ):
        try:
            fn()
            evil_blocked = False
        except CHAT_STORE.StoreSecurityError:
            pass
    check(S, "sec: symlinked chat/presets and FIFO rejected without blocking or modifying outside target",
          evil_blocked and st_jail.list_chats() == []
          and open(secret_file).read() == '{"id":"secret","title":"OUTSIDE"}')

    # Size limits & field validation
    lim_home = os.path.join(work, "home-limits")
    st_lim = CHAT_STORE.ChatStore(lim_home, api_key=KEY)
    check(S, "sec: ChatStore creation is lazy (zero dirs created before first write)",
          not os.path.exists(lim_home) and st_lim.list_chats() == [] and not os.path.exists(lim_home))
    bad_payloads = [
        ({"title": "a" * (CHAT_STORE.MAX_TITLE_LEN + 1), "messages": []}, CHAT_STORE.StoreLimitError),
        ({"title": "t", "system_prompt": "s" * (CHAT_STORE.MAX_SYSTEM_PROMPT_LEN + 1), "messages": []}, CHAT_STORE.StoreLimitError),
        ({"title": "t", "messages": [{"role": "user", "content": "hi"}] * (CHAT_STORE.MAX_MESSAGES_PER_CHAT + 1)}, CHAT_STORE.StoreLimitError),
        ({"title": "t", "messages": [{"role": "system", "content": "inject"}]}, CHAT_STORE.StoreError),
        ({"title": "t\x00null", "messages": []}, CHAT_STORE.StoreError),
        ({"title": "t", "params": {"temperature": 5.0}, "messages": []}, CHAT_STORE.StoreError),
        ({"title": "t", "params": {"top_p": 0.0}, "messages": []}, CHAT_STORE.StoreError),
        ({"title": "t", "params": {"max_tokens": -1}, "messages": []}, CHAT_STORE.StoreError),
    ]
    lim_ok = True
    for pay, etype in bad_payloads:
        try:
            st_lim.create_chat(pay)
            lim_ok = False
        except etype:
            pass
    check(S, "sec: store enforces title/system/message count/role/null/sampling bounds", lim_ok)
    try:
        st_lim.put_presets({"presets": [{"id": "default", "name": "Override", "system_prompt": "x"}]})
        check(S, "sec: custom preset cannot shadow built-in preset ID", False)
    except CHAT_STORE.StoreError:
        check(S, "sec: custom preset cannot shadow built-in preset ID", True)

    # === 2. Atomic write, 0700/0600 permissions, tmp cleanup on failure, conflict backup, redaction ===
    unit_home = os.path.join(work, "home-unit")
    st_u = CHAT_STORE.ChatStore(unit_home, api_key=KEY)
    c1 = st_u.create_chat({
        "id": "chat-alpha",
        "title": "Alpha " + KEY,
        "model": "qwen4-35b-a3b",
        "preset_id": "coding",
        "system_prompt": "Be exact.",
        "params": {"temperature": 0.2, "top_p": 0.9, "max_tokens": 2048, "reasoning_effort": "high"},
        "messages": [
            {"role": "user", "content": "Read /home/alice/secret.txt with Bearer " + KEY},
            {"role": "assistant", "content": "Use sk_test_1234567890abcdef", "reasoning": "thinking", "think_secs": 1.2},
        ],
    })
    c1_path = os.path.join(unit_home, "chats", "chat-alpha.json")
    raw_disk = open(c1_path, encoding="utf-8").read()
    check(S, "store: atomic create -> 0700 chats dir, 0600 chat file, zero .tmp leftovers, active key redacted",
          c1["rev"] == 1 and (os.stat(os.path.join(unit_home, "chats")).st_mode & 0o777) == 0o700
          and (os.stat(c1_path).st_mode & 0o777) == 0o600
          and not [n for n in os.listdir(os.path.join(unit_home, "chats")) if n.endswith(".tmp")]
          and KEY not in raw_disk and "(redacted)" in raw_disk)

    # Export sanitization strips paths, bearer tokens, sk_ tokens, and active key
    md_out = CHAT_STORE.export_chat_markdown(c1, api_key=KEY)
    json_out = json.dumps(CHAT_STORE.sanitize_chat_for_export(c1, api_key=KEY))
    check(S, "store: export strips host paths (/home/...), Bearer tokens, sk_ tokens, and API key",
          "/home/alice" not in md_out and "sk_test_" not in md_out and KEY not in md_out
          and "/home/alice" not in json_out and "sk_test_" not in json_out and KEY not in json_out
          and "<path>" in md_out and "(redacted)" in md_out, md_out[:200])

    # Simulated atomic replace failure leaves zero .tmp files and preserves original content
    orig_replace = CHAT_STORE.os.replace
    try:
        def boom(*a, **kw):
            raise OSError("simulated disk full")
        CHAT_STORE.os.replace = boom
        try:
            st_u.put_chat("chat-alpha", {"title": "Broken", "messages": [], "expected_rev": 1})
            failed_clean = False
        except OSError:
            failed_clean = True
    finally:
        CHAT_STORE.os.replace = orig_replace
    check(S, "store: failed atomic write cleans up .tmp file and keeps previous valid file intact",
          failed_clean and not [n for n in os.listdir(os.path.join(unit_home, "chats")) if n.endswith(".tmp")]
          and st_u.get_chat("chat-alpha")["rev"] == 1)

    # Revision bump + conflict backup on stale expected_rev
    c1_v2 = st_u.put_chat("chat-alpha", {"title": "Alpha v2", "expected_rev": 1})
    conflict_ok = False
    backup_name = None
    try:
        st_u.put_chat("chat-alpha", {"title": "Stale " + KEY, "expected_rev": 1})
    except CHAT_STORE.StoreConflictError as ce:
        backup_name = ce.extra.get("conflict_backup")
        conflict_ok = ce.status == 409 and ce.extra.get("current", {}).get("rev") == 2 and bool(backup_name)
    backup_path = os.path.join(unit_home, "chats", "conflicts", backup_name) if backup_name else ""
    check(S, "store: stale expected_rev -> 409 conflict with current doc + 0600 redacted conflict backup",
          c1_v2["rev"] == 2 and conflict_ok and os.path.isfile(backup_path)
          and (os.stat(backup_path).st_mode & 0o777) == 0o600
          and KEY not in open(backup_path, encoding="utf-8").read())

    # Presets persistence (0600) + search
    pr_saved = st_u.put_presets({"expected_rev": 0, "presets": [
        {"id": "p-rust", "name": "Rust Tutor", "system_prompt": "Teach ownership clearly.", "temperature": 0.3, "top_p": 0.95, "max_tokens": 1024}
    ]})
    pr_path = os.path.join(unit_home, "presets.json")
    check(S, "store: presets saved atomically with 0600, builtins preserved, custom preset returned",
          pr_saved["rev"] == 1 and len(pr_saved["builtins"]) == 4 and len(pr_saved["presets"]) == 1
          and (os.stat(pr_path).st_mode & 0o777) == 0o600
          and st_u.get_presets()["presets"][0]["id"] == "p-rust")

    # === 3. Live HTTP routes on router (loopback disk mode, non-loopback browser mode, --no-ui) & bline-ui ===
    pf, _ = fake("chatfake")
    http_home = os.path.join(work, "home-http")
    err_http = os.path.join(work, "router-chat.err")
    rp, rproc = start_router([pf], extra=["--sysfs", "", "--procfs", "", "--health-interval", "300",
                                          "--bline-home", http_home], errpath=err_http)
    time.sleep(0.3)
    check(S, "http: router starts with zero disk chat dirs created (lazy, zero idle cost)",
          not os.path.exists(os.path.join(http_home, "chats")))

    # Asset allow-list route (no auth needed for static shell JS; traversal rejected)
    for asset in ("theme.js", "app.js", "chat.js"):
        st, h, body = req(rp, "GET", "/ui/assets/" + asset)
        check(S, "http: GET /ui/assets/%s -> 200 JS + tighter CSP" % asset,
              st == 200 and h.get("content-type") == "text/javascript; charset=utf-8"
              and h.get("content-security-policy") == LIB.CSP and len(body) > 50, (st, h))
    for bad in ("/ui/assets/../bline-router.py", "/ui/assets/..%2fbline-router.py", "/ui/assets/index.html", "/ui/assets/evil.js"):
        check(S, "http: asset traversal/non-allowlisted %s -> 404" % bad, req(rp, "GET", bad)[0] == 404)

    # Auth-first on all chat/preset routes (401 before body read; query key rejected)
    for meth, pth in (("GET", "/ui/api/chats"), ("POST", "/ui/api/chats"), ("DELETE", "/ui/api/chats"),
                      ("GET", "/ui/api/chats/c1"), ("PUT", "/ui/api/chats/c1"), ("DELETE", "/ui/api/chats/c1"),
                      ("GET", "/ui/api/presets"), ("PUT", "/ui/api/presets")):
        st, h, _ = req(rp, meth, pth, body=b'{"title":"x"}' if meth in ("POST", "PUT") else None)
        check(S, "http: unauth %s %s -> 401 + Bearer" % (meth, pth), st == 401 and h.get("www-authenticate") == "Bearer", st)
    check(S, "http: key in query string -> 401", req(rp, "GET", "/ui/api/chats?key=" + KEY)[0] == 401)

    # Path traversal over HTTP -> 400
    for bad_path in ("/ui/api/chats/..%2fapi-key", "/ui/api/chats/a/b", "/ui/api/chats/.hidden", "/ui/api/chats/conflicts"):
        check(S, "http: bad chat id %s -> 400" % bad_path, req(rp, "GET", bad_path, key=KEY)[0] == 400)

    # Oversized POST/PUT body -> 413 BEFORE reading body (tested via raw headers so there is no EPIPE race)
    auth_hdr = ("Authorization: Bearer " + KEY + "\r\n").encode()
    raw_big_chat = raw_send(rp, b"POST /ui/api/chats HTTP/1.1\r\nHost: x\r\n" + auth_hdr
                            + b"Content-Length: " + str(CHAT_STORE.MAX_CHAT_BODY_BYTES + 16).encode()
                            + b"\r\nContent-Type: application/json\r\n\r\n")
    check(S, "http: oversized chat body -> 413 before reading body", parse_http(raw_big_chat)[0] == 413)
    raw_big_pr = raw_send(rp, b"PUT /ui/api/presets HTTP/1.1\r\nHost: x\r\n" + auth_hdr
                          + b"Content-Length: " + str(CHAT_STORE.MAX_PRESETS_BODY_BYTES + 16).encode()
                          + b"\r\nContent-Type: application/json\r\n\r\n")
    check(S, "http: oversized presets body -> 413 before reading body", parse_http(raw_big_pr)[0] == 413)

    # Loopback disk CRUD + search + conflict + presets roundtrip
    st, h, body = req(rp, "GET", "/ui/api/chats", key=KEY)
    d = json.loads(body)
    check(S, "http loopback: GET /ui/api/chats -> 200 storage=disk, empty list, security headers",
          st == 200 and d["storage"] == "disk" and d["chats"] == [] and h.get("content-security-policy") == LIB.CSP, (st, d))
    st, _, body = req(rp, "POST", "/ui/api/chats", key=KEY,
                      body=json.dumps({"title": "Kernel debug", "system_prompt": "Focus on xe driver",
                                       "messages": [{"role": "user", "content": "Check PCIe AER"}]}).encode(),
                      headers={"Content-Type": "application/json"})
    created = json.loads(body)
    cid = created.get("id", "")
    check(S, "http loopback: POST /ui/api/chats -> 201 rev=1", st == 201 and created["rev"] == 1 and bool(cid), (st, created))
    st, _, body = req(rp, "GET", "/ui/api/chats/" + cid, key=KEY)
    check(S, "http loopback: GET /ui/api/chats/<id> -> 200 full doc", st == 200 and json.loads(body)["title"] == "Kernel debug")
    st, _, body = req(rp, "GET", "/ui/api/chats?q=pcie", key=KEY)
    sres = json.loads(body)["chats"]
    check(S, "http loopback: search ?q=pcie finds message match with snippet",
          st == 200 and len(sres) == 1 and sres[0]["id"] == cid and "PCIe" in sres[0].get("match_snippet", ""), sres)
    st, _, body = req(rp, "PUT", "/ui/api/chats/" + cid, key=KEY,
                      body=json.dumps({"title": "Kernel debug renamed", "expected_rev": 1}).encode(),
                      headers={"Content-Type": "application/json"})
    check(S, "http loopback: PUT rename -> 200 rev=2", st == 200 and json.loads(body)["rev"] == 2 and json.loads(body)["title"] == "Kernel debug renamed")
    st, _, body = req(rp, "PUT", "/ui/api/chats/" + cid, key=KEY,
                      body=json.dumps({"title": "Stale tab", "expected_rev": 1}).encode(),
                      headers={"Content-Type": "application/json"})
    cd = json.loads(body)
    check(S, "http loopback: stale PUT -> 409 conflict + current + conflict_backup",
          st == 409 and cd["current"]["rev"] == 2 and bool(cd.get("conflict_backup")), (st, cd))
    st, _, body = req(rp, "PUT", "/ui/api/presets", key=KEY,
                      body=json.dumps({"expected_rev": 0, "presets": [{"id": "p-ops", "name": "Ops", "system_prompt": "Short"}]}).encode(),
                      headers={"Content-Type": "application/json"})
    check(S, "http loopback: PUT + GET /ui/api/presets -> 200 saved",
          st == 200 and json.loads(body)["presets"][0]["id"] == "p-ops"
          and json.loads(req(rp, "GET", "/ui/api/presets", key=KEY)[2])["presets"][0]["name"] == "Ops")
    st, _, body = req(rp, "DELETE", "/ui/api/chats/" + cid, key=KEY)
    check(S, "http loopback: DELETE /ui/api/chats/<id> -> 200 and gone (404)",
          st == 200 and json.loads(body) == {"deleted": True, "id": cid}
          and req(rp, "GET", "/ui/api/chats/" + cid, key=KEY)[0] == 404)

    # Check stderr logs carry zero keys and zero search queries
    time.sleep(0.1)
    log_txt = open(err_http).read()
    check(S, "http: router stderr logs contain no API key and no ?q= query string",
          KEY not in log_txt and "pcie" not in log_txt and "?q=" not in log_txt, log_txt[-200:])

    # Non-loopback shared-key team bind -> browser-local storage mode (disk OFF, writes refused with 403!)
    lan_home = os.path.join(work, "home-lan")
    rp_lan = free_port()
    spawn([ROUTER, "--listen", "0.0.0.0:%d" % rp_lan, "--key-file", KEYFILE,
           "--backend", "http://127.0.0.1:%d" % pf, "--sysfs", "", "--procfs", "",
           "--health-interval", "300", "--bline-home", lan_home])
    wait_tcp(rp_lan)
    st, _, body = req(rp_lan, "GET", "/ui/api/chats", key=KEY)
    ld = json.loads(body)
    check(S, "http non-loopback (0.0.0.0): GET /ui/api/chats -> 200 storage=browser, empty, zero disk files",
          st == 200 and ld["storage"] == "browser" and ld["chats"] == [] and not os.path.exists(lan_home), (st, ld))
    check(S, "http non-loopback: POST/PUT/DELETE chats & PUT presets refused with 403 storage_disabled",
          req(rp_lan, "POST", "/ui/api/chats", key=KEY, body=b'{"title":"x","messages":[]}')[0] == 403
          and req(rp_lan, "GET", "/ui/api/chats/c1", key=KEY)[0] == 403
          and req(rp_lan, "PUT", "/ui/api/chats/c1", key=KEY, body=b'{"title":"x"}')[0] == 403
          and req(rp_lan, "DELETE", "/ui/api/chats/c1", key=KEY)[0] == 403
          and req(rp_lan, "PUT", "/ui/api/presets", key=KEY, body=b'{"presets":[]}')[0] == 403
          and not os.path.exists(lan_home))
    st, _, body = req(rp_lan, "GET", "/ui/api/presets", key=KEY)
    lp = json.loads(body)
    check(S, "http non-loopback: GET /ui/api/presets -> 200 storage=browser + 4 builtins, empty custom",
          st == 200 and lp["storage"] == "browser" and len(lp["builtins"]) == 4 and lp["presets"] == [], lp)

    # Single-copy bline-ui.py shares the exact same chat/preset/asset routes
    ui_home = os.path.join(work, "home-ui")
    pu, _ = start_ui("http://127.0.0.1:%d" % pf, extra=["--sysfs", "", "--procfs", "", "--key-file", KEYFILE,
                                                        "--bline-home", ui_home])
    st, _, body = req(pu, "POST", "/ui/api/chats", key=KEY,
                      body=json.dumps({"title": "Single copy chat", "messages": [{"role": "user", "content": "hi"}]}).encode(),
                      headers={"Content-Type": "application/json"})
    check(S, "single bline-ui: POST /ui/api/chats + /ui/assets/chat.js work identically",
          st == 201 and req(pu, "GET", "/ui/assets/chat.js")[0] == 200
          and len(json.loads(req(pu, "GET", "/ui/api/chats", key=KEY)[2])["chats"]) == 1)

    # --no-ui turns off assets, chats, media, and presets completely (404)
    rn, _ = start_router([pf], extra=["--sysfs", "", "--no-ui"])
    check(S, "--no-ui: /ui/assets/theme.js, /ui/api/chats, /ui/api/media, /ui/api/presets -> 404",
          req(rn, "GET", "/ui/assets/theme.js")[0] == 404
          and req(rn, "GET", "/ui/api/chats", key=KEY)[0] == 404
          and req(rn, "POST", "/ui/api/media", key=KEY, body=b"abc")[0] == 404
          and req(rn, "GET", "/ui/api/media/" + "a" * 64 + ".png", key=KEY)[0] == 404
          and req(rn, "GET", "/ui/api/presets", key=KEY)[0] == 404)

    # === 4. Task 2 — Vision & File Attachments (security first: magic bytes, traversal, symlinks, limits, auth, forwarding) ===
    import base64
    import hashlib
    valid_png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    valid_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    valid_webp = b"RIFF\x1a\x00\x00\x00WEBPVP8L\r\x00\x00\x00/\x00\x00\x00\x10\x07\x10\x11\x11\x88\x88\xfe\x07\x00"
    svg_payload = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><rect width="10" height="10"/></svg>'
    gif_payload = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
    png_sha = hashlib.sha256(valid_png).hexdigest()
    jpg_sha = hashlib.sha256(valid_jpg).hexdigest()
    webp_sha = hashlib.sha256(valid_webp).hexdigest()

    # Media jail security: symlinked media/ dir, symlinked file, FIFO, tampered media on disk
    sym_media_home = os.path.join(work, "home-sym-media")
    os.makedirs(os.path.join(sym_media_home, "chats"), mode=0o700, exist_ok=True)
    os.symlink(outside, os.path.join(sym_media_home, "chats", "media"))
    st_sym_m = CHAT_STORE.ChatStore(sym_media_home, api_key=KEY)
    sym_m_blocked = True
    for fn in (
        lambda: st_sym_m.put_media(valid_png, claimed_mime="image/png", name="pic.png"),
        lambda: st_sym_m.get_media(png_sha + ".png"),
    ):
        try:
            fn()
            sym_m_blocked = False
        except CHAT_STORE.StoreSecurityError:
            pass
    check(S, "media sec: symlinked chats/media/ fails closed on put_media and get_media", sym_m_blocked)

    mjail_home = os.path.join(work, "home-media-jail")
    os.makedirs(os.path.join(mjail_home, "chats", "media"), mode=0o700, exist_ok=True)
    os.symlink(secret_file, os.path.join(mjail_home, "chats", "media", png_sha + ".png"))
    os.mkfifo(os.path.join(mjail_home, "chats", "media", jpg_sha + ".jpg"))
    # Tampered SVG file dropped directly on disk with valid-looking .png SHA name
    tamper_sha = hashlib.sha256(svg_payload).hexdigest()
    open(os.path.join(mjail_home, "chats", "media", tamper_sha + ".png"), "wb").write(svg_payload)
    # Valid PNG stored under a mismatched SHA name (integrity tampering)
    wrong_sha = "0" * 64
    open(os.path.join(mjail_home, "chats", "media", wrong_sha + ".png"), "wb").write(valid_png)
    # Valid JPEG stored under a .png extension (MIME mismatch tampering)
    open(os.path.join(mjail_home, "chats", "media", jpg_sha + ".png"), "wb").write(valid_jpg)
    st_mj = CHAT_STORE.ChatStore(mjail_home, api_key=KEY)
    mj_ok = True
    for fn in (
        lambda: st_mj.put_media(valid_png, claimed_mime="image/png"),
        lambda: st_mj.get_media(png_sha + ".png"),
        lambda: st_mj.put_media(valid_jpg, claimed_mime="image/jpeg"),
        lambda: st_mj.get_media(jpg_sha + ".jpg"),
        lambda: st_mj.get_media(tamper_sha + ".png"),
        lambda: st_mj.get_media(wrong_sha + ".png"),
        lambda: st_mj.get_media(jpg_sha + ".png"),
    ):
        try:
            fn()
            mj_ok = False
        except CHAT_STORE.StoreSecurityError:
            pass
    check(S, "media sec: symlinked media file, FIFO, tampered SVG/hash/ext on disk all fail closed",
          mj_ok and open(secret_file).read() == '{"id":"secret","title":"OUTSIDE"}')

    # Unit checks: magic-byte accept vs SVG/GIF/HTML/size limit rejection, 0600/0700 perms, dedup, attachment limits
    munit_home = os.path.join(work, "home-media-unit")
    st_mu = CHAT_STORE.ChatStore(munit_home, api_key=KEY)
    bad_uploads = [
        (b"", "image/png", CHAT_STORE.StoreError),
        (svg_payload, "image/svg+xml", CHAT_STORE.StoreMediaTypeError),
        (svg_payload, "image/png", CHAT_STORE.StoreMediaTypeError),       # spoofed Content-Type
        (b"<html><script>alert(1)</script></html>", "image/jpeg", CHAT_STORE.StoreMediaTypeError),
        (gif_payload, "image/gif", CHAT_STORE.StoreMediaTypeError),
        (gif_payload, "image/png", CHAT_STORE.StoreMediaTypeError),       # GIF spoofed as PNG
        (valid_png + b"\x00" * (CHAT_STORE.MAX_MEDIA_BYTES + 1), "image/png", CHAT_STORE.StoreLimitError),
    ]
    bad_up_ok = True
    for payload_b, mime_s, etype in bad_uploads:
        try:
            st_mu.put_media(payload_b, claimed_mime=mime_s, name="bad")
            bad_up_ok = False
        except etype:
            pass
    check(S, "media sec: put_media rejects empty, SVG (even spoofed as PNG), HTML, GIF, and >6 MiB",
          bad_up_ok and not os.path.exists(munit_home))

    m_png = st_mu.put_media(valid_png, claimed_mime="image/png", name="/home/alice/secret/" + KEY + "-diagram.png")
    m_png2 = st_mu.put_media(valid_png, claimed_mime="application/octet-stream", name="dup.png")
    m_jpg = st_mu.put_media(valid_jpg, claimed_mime="image/jpeg", name="photo.jpeg")
    m_webp = st_mu.put_media(valid_webp, claimed_mime="image/webp", name="shot.webp")
    got_png, got_png_mime = st_mu.get_media(m_png["media_file"])
    got_jpg, got_jpg_mime = st_mu.get_media(m_jpg["media_file"])
    got_webp, got_webp_mime = st_mu.get_media(m_webp["media_file"])
    media_dir_p = os.path.join(munit_home, "chats", "media")
    png_disk_p = os.path.join(media_dir_p, m_png["media_file"])
    check(S, "media store: PNG/JPEG/WebP saved atomically (0700/0600, SHA-256 names, dedup, path/key stripped from display name)",
          m_png["media_file"] == png_sha + ".png" and m_png["deduplicated"] is False
          and m_png2["media_file"] == png_sha + ".png" and m_png2["deduplicated"] is True
          and m_jpg["media_file"] == jpg_sha + ".jpg" and m_webp["media_file"] == webp_sha + ".webp"
          and got_png == valid_png and got_png_mime == "image/png"
          and got_jpg == valid_jpg and got_jpg_mime == "image/jpeg"
          and got_webp == valid_webp and got_webp_mime == "image/webp"
          and (os.stat(media_dir_p).st_mode & 0o777) == 0o700
          and (os.stat(png_disk_p).st_mode & 0o777) == 0o600
          and "/home/alice" not in m_png["name"] and KEY not in m_png["name"]
          and not [n for n in os.listdir(media_dir_p) if n.endswith(".tmp")])

    # Chat attachments sanitization: max 4 images, max 4 text files, <= 512 KiB text, zero base64 dataUrl in chat JSON,
    # and hostile traversal media_file values stripped before saving
    c_att = st_mu.create_chat({
        "id": "chat-attach",
        "title": "Vision test",
        "messages": [{
            "role": "user",
            "content": "Inspect these",
            "had_image": True,
            "attachments": [
                {"kind": "image", "name": "../../etc/diagram.png", "mime": "image/png", "size": len(valid_png),
                 "media_file": m_png["media_file"], "sha256": png_sha,
                 "dataUrl": "data:image/png;base64," + base64.b64encode(valid_png).decode()},
                {"kind": "image", "name": "evil-ref.png", "mime": "image/svg+xml",
                 "media_file": "../../api-key"},
                {"kind": "text", "name": "/home/alice/code.py", "mime": "text/x-python",
                 "text": "token = '" + KEY + "'\npath = '/home/alice/secret.txt'\n", "lines": 2},
            ],
        }],
    })
    c_att_disk = open(os.path.join(munit_home, "chats", "chat-attach.json"), encoding="utf-8").read()
    c_att_md = CHAT_STORE.export_chat_markdown(c_att, api_key=KEY)
    evil_ref_att = c_att["messages"][0]["attachments"][1]
    check(S, "attachments store: strips base64 dataUrl, traversal media_file, disallowed mime & host paths; redacts key",
          "data:image/" not in c_att_disk and "base64" not in c_att_disk and KEY not in c_att_disk
          and "api-key" not in c_att_disk and "svg" not in c_att_disk
          and "media_file" not in evil_ref_att and "mime" not in evil_ref_att
          and c_att["messages"][0]["attachments"][0]["name"] == "diagram.png"
          and c_att["messages"][0]["attachments"][2]["name"] == "code.py"
          and "/home/alice" not in c_att_md and KEY not in c_att_md and "[Attached image: diagram.png" in c_att_md)

    att_limit_ok = True
    for bad_atts, etype in (
        ([{"kind": "image", "name": "a.png", "media_file": m_png["media_file"]}] * 5, CHAT_STORE.StoreLimitError),
        ([{"kind": "text", "name": "a.txt", "text": "ok"}] * 5, CHAT_STORE.StoreLimitError),
        ([{"kind": "text", "name": "big.txt", "text": "x" * (CHAT_STORE.MAX_TEXT_ATTACHMENT_BYTES + 1)}], CHAT_STORE.StoreLimitError),
        ([{"kind": "text", "name": "bin.dat", "text": "abc\x00def"}], CHAT_STORE.StoreError),
    ):
        try:
            st_mu.create_chat({"title": "bad", "messages": [{"role": "user", "content": "x", "attachments": bad_atts}]})
            att_limit_ok = False
        except etype:
            pass
    check(S, "attachments store: enforces max 4 images, max 4 text files, <=512 KiB text, and rejects NUL bytes", att_limit_ok)

    # Live HTTP /ui/api/media security & roundtrip on loopback router, non-loopback router, and single-copy bline-ui
    check(S, "http media: unauth POST/GET and ?key= query string -> 401 + Bearer",
          req(rp, "POST", "/ui/api/media", body=valid_png, headers={"Content-Type": "image/png"})[0] == 401
          and req(rp, "GET", "/ui/api/media/" + png_sha + ".png")[0] == 401
          and req(rp, "GET", "/ui/api/media/" + png_sha + ".png?key=" + KEY)[0] == 401)
    raw_unauth_big = raw_send(rp, b"POST /ui/api/media HTTP/1.1\r\nHost: x\r\nContent-Length: 7000000\r\nContent-Type: image/png\r\n\r\n")
    raw_auth_big = raw_send(rp, b"POST /ui/api/media HTTP/1.1\r\nHost: x\r\n" + auth_hdr
                            + b"Content-Length: " + str(CHAT_STORE.MAX_MEDIA_BYTES + 16).encode()
                            + b"\r\nContent-Type: image/png\r\n\r\n")
    check(S, "http media: unauth huge upload -> 401 before body; auth >6 MiB upload -> 413 before body",
          parse_http(raw_unauth_big)[0] == 401 and parse_http(raw_auth_big)[0] == 413)
    for bad_m in ("/ui/api/media/..%2fapi-key", "/ui/api/media/../api-key", "/ui/api/media/" + png_sha + ".svg",
                  "/ui/api/media/" + png_sha + ".gif", "/ui/api/media/short.png", "/ui/api/media/a/b.png"):
        check(S, "http media: traversal/disallowed ext %s -> 400" % bad_m, req(rp, "GET", bad_m, key=KEY)[0] == 400)
    check(S, "http media: SVG upload (direct and spoofed as image/png) + GIF -> 415",
          req(rp, "POST", "/ui/api/media", key=KEY, body=svg_payload, headers={"Content-Type": "image/svg+xml"})[0] == 415
          and req(rp, "POST", "/ui/api/media", key=KEY, body=svg_payload, headers={"Content-Type": "image/png"})[0] == 415
          and req(rp, "POST", "/ui/api/media", key=KEY, body=gif_payload, headers={"Content-Type": "image/png"})[0] == 415)

    st_u1, h_u1, b_u1 = req(rp, "POST", "/ui/api/media", key=KEY, body=valid_png,
                            headers={"Content-Type": "image/png", "X-Filename": "chart.png"})
    st_u2, _, b_u2 = req(rp, "POST", "/ui/api/media", key=KEY, body=valid_png,
                         headers={"Content-Type": "image/png", "X-Filename": "chart-dup.png"})
    mu1 = json.loads(b_u1)
    mu2 = json.loads(b_u2)
    st_g1, h_g1, b_g1 = req(rp, "GET", "/ui/api/media/" + mu1["media_file"], key=KEY)
    st_hd, h_hd, b_hd = req(rp, "HEAD", "/ui/api/media/" + mu1["media_file"], key=KEY)
    check(S, "http media: PNG upload (201), dedup repeat (200), GET/HEAD return exact bytes + strict security headers",
          st_u1 == 201 and mu1["media_file"] == png_sha + ".png" and mu1["deduplicated"] is False
          and st_u2 == 200 and mu2["deduplicated"] is True
          and st_g1 == 200 and b_g1 == valid_png and h_g1.get("content-type") == "image/png"
          and h_g1.get("content-security-policy") == LIB.CSP
          and h_g1.get("x-content-type-options") == "nosniff"
          and h_g1.get("cache-control") == "no-store"
          and h_g1.get("cross-origin-resource-policy") == "same-origin"
          and st_hd == 200 and b_hd == b"" and int(h_hd.get("content-length", "0")) == len(valid_png),
          (st_u1, st_u2, st_g1, h_g1))

    # JPEG and WebP upload + fetch roundtrip over HTTP
    st_j, _, b_j = req(rp, "POST", "/ui/api/media", key=KEY, body=valid_jpg, headers={"Content-Type": "image/jpeg"})
    st_w, _, b_w = req(rp, "POST", "/ui/api/media", key=KEY, body=valid_webp, headers={"Content-Type": "image/webp"})
    mj_meta = json.loads(b_j)
    mw_meta = json.loads(b_w)
    st_jg, h_jg, b_jg = req(rp, "GET", "/ui/api/media/" + mj_meta["media_file"], key=KEY)
    st_wg, h_wg, b_wg = req(rp, "GET", "/ui/api/media/" + mw_meta["media_file"], key=KEY)
    check(S, "http media: JPEG & WebP upload + fetch roundtrip with sniffed Content-Type",
          st_j == 201 and st_jg == 200 and b_jg == valid_jpg and h_jg.get("content-type") == "image/jpeg"
          and st_w == 201 and st_wg == 200 and b_wg == valid_webp and h_wg.get("content-type") == "image/webp")

    # Non-loopback (0.0.0.0) refuses server-side media storage (403, zero disk dirs)
    check(S, "http non-loopback: POST/GET /ui/api/media refused with 403 storage_disabled and zero disk writes",
          req(rp_lan, "POST", "/ui/api/media", key=KEY, body=valid_png, headers={"Content-Type": "image/png"})[0] == 403
          and req(rp_lan, "GET", "/ui/api/media/" + png_sha + ".png", key=KEY)[0] == 403
          and not os.path.exists(lan_home))

    # Single-copy bline-ui.py shares /ui/api/media identically
    st_sui, _, b_sui = req(pu, "POST", "/ui/api/media", key=KEY, body=valid_png, headers={"Content-Type": "image/png"})
    sui_meta = json.loads(b_sui)
    st_suig, _, b_suig = req(pu, "GET", "/ui/api/media/" + sui_meta["media_file"], key=KEY)
    check(S, "single bline-ui: POST + GET /ui/api/media work identically",
          st_sui == 201 and st_suig == 200 and b_suig == valid_png)

    # Agent routes exist but stay OFF by default (no agent.json): no key -> 401, key -> 403 agent_disabled.
    ag_nokey = req(rp, "GET", "/ui/api/agent/config")
    ag_key = req(rp, "GET", "/ui/api/agent/config", key=KEY)
    ag_turn = req(rp, "POST", "/ui/api/agent/turn", key=KEY, body=b"{}")
    check(S, "sec: agent routes stay disabled by default (401 without key, 403 agent_disabled with key)",
          ag_nokey[0] == 401 and ag_key[0] == 403 and ag_turn[0] == 403
          and b"agent_disabled" in ag_key[2] and b"agent_disabled" in ag_turn[2],
          (ag_nokey[0], ag_key[0], ag_turn[0], ag_key[2][:80]))

    # Vision modality detection & data: URI forwarding end-to-end through router to fake-backend.py
    st_mt, _, b_mt = req(rp, "GET", "/v1/models", key=KEY)
    mt_mods = json.loads(b_mt)["data"][0].get("architecture", {}).get("input_modalities")
    png_data_uri = "data:image/png;base64," + base64.b64encode(valid_png).decode()
    webp_data_uri = "data:image/webp;base64," + base64.b64encode(valid_webp).decode()
    st_novis, _, b_novis = req(rp, "POST", "/v1/chat/completions", key=KEY,
                               body=json.dumps({
                                   "model": "qwen4-35b-a3b",
                                   "messages": [{"role": "user", "content": [
                                       {"type": "text", "text": "describe"},
                                       {"type": "image_url", "image_url": {"url": png_data_uri}},
                                   ]}],
                               }).encode(),
                               headers={"Content-Type": "application/json"})
    check(S, "vision modality off: /v1/models declares ['text']; image_url rejected with 400 XEN_VISION=1",
          st_mt == 200 and mt_mods == ["text"] and st_novis == 400 and b"XEN_VISION=1" in b_novis,
          (mt_mods, st_novis, b_novis[:160]))

    pf_vis, _ = fake("visfake", extra=["--vision"])
    err_vis = os.path.join(work, "router-vis.err")
    rp_vis, _ = start_router([pf_vis], extra=["--sysfs", "", "--procfs", "", "--health-interval", "300"], errpath=err_vis)
    st_mv, _, b_mv = req(rp_vis, "GET", "/v1/models", key=KEY)
    mv_mods = json.loads(b_mv)["data"][0].get("architecture", {}).get("input_modalities")
    st_vis, _, b_vis = req(rp_vis, "POST", "/v1/chat/completions", key=KEY,
                           body=json.dumps({
                               "model": "qwen4-35b-a3b",
                               "messages": [{"role": "user", "content": [
                                   {"type": "text", "text": "compare two images"},
                                   {"type": "image_url", "image_url": {"url": png_data_uri}},
                                   {"type": "image_url", "image_url": {"url": webp_data_uri}},
                               ]}],
                           }).encode(),
                           headers={"Content-Type": "application/json"})
    last_vis = json.loads(req(pf_vis, "GET", "/fake/last-chat")[2])["last_chat"]
    time.sleep(0.1)
    vis_logs = open(err_vis).read()
    http_logs2 = open(err_http).read()
    check(S, "vision modality on: /v1/models declares ['text','image'], data: URIs forward intact, zero keys/base64 in logs",
          st_mv == 200 and mv_mods == ["text", "image"]
          and st_vis == 200 and "saw 2 image(s)" in json.loads(b_vis)["choices"][0]["message"]["content"]
          and last_vis["image_count"] == 2 and last_vis["all_data_uri"] is True
          and last_vis["image_mimes"] == ["image/png", "image/webp"]
          and last_vis["image_bytes"] == [len(valid_png), len(valid_webp)]
          and KEY not in vis_logs and KEY not in http_logs2 and "data:image" not in vis_logs,
          (mv_mods, st_vis, last_vis))


# -------------------------------------------------------------- section: router
def sec_router(work):
    S = "router"
    html_bytes = open(INDEX, "rb").read()
    err1 = os.path.join(work, "router1.err")
    pa, _ = fake("alpha")
    pb, _ = fake("beta")
    rp, _ = start_router([pa, pb], extra=["--sysfs", "", "--queue-timeout", "2"], errpath=err1)

    err = wait_line(err1)
    check(S, "startup stderr exact", err == "bline-router: listening on 127.0.0.1:%d, 2 copies, key on\n" % rp, repr(err))

    st, h, body = req(rp, "GET", "/")
    check(S, "GET / without key -> 302 redirect to /ui + security headers",
          st == 302 and h.get("location") == "/ui" and body == b""
          and h.get("cache-control") == "no-store" and h.get("x-content-type-options") == "nosniff"
          and h.get("content-security-policy") == LIB.CSP, (st, h))
    st, h, body = req(rp, "HEAD", "/")
    check(S, "HEAD / -> 302 redirect to /ui, empty body",
          st == 302 and h.get("location") == "/ui" and body == b"", (st, h))
    st, h, body = req(rp, "GET", "/ui")
    check(S, "GET /ui without key -> 200 + shell bytes + security headers",
          st == 200 and body == html_bytes and h.get("content-type") == "text/html; charset=utf-8"
          and h.get("cache-control") == "no-store" and h.get("x-content-type-options") == "nosniff"
          and h.get("content-security-policy") == LIB.CSP, (st, h))
    st, h, body = req(rp, "HEAD", "/ui")
    check(S, "HEAD /ui -> 200, Content-Length == shell size, empty body",
          st == 200 and int(h.get("content-length", "-1")) == len(html_bytes) and body == b"", (st, h, len(body)))
    st, h, body = req(rp, "GET", "/ui/")
    check(S, "GET /ui/ -> 200 shell", st == 200 and body == html_bytes, st)

    st, h, body = req(rp, "GET", "/ui/api/status")
    e = json.loads(body)["error"] if st == 401 else None
    check(S, "GET /ui/api/status without key -> 401 envelope + WWW-Authenticate",
          st == 401 and e == {"message": "invalid or missing API key", "type": "authentication_error", "code": 401}
          and h.get("www-authenticate") == "Bearer", (st, e, h))

    def ready():
        st, _, body = req(rp, "GET", "/ui/api/status", key=KEY)
        if st != 200:
            return None
        p = json.loads(body)
        if all(c["up"] and c["metrics_ok"] and c["decode_tps"] for c in p["copies"]):
            return p
        return None

    p = poll(ready, timeout=15)
    check(S, "status (keyed): both copies up + metrics_ok + decode_tps", p is not None)
    if p:
        check(S, "status: top-level shape",
              set(p) == {"schema_version", "mode", "credit", "api_base_url", "key_file_path", "waiting",
                         "total_decode_tps", "copies", "gpus"}
              and p["schema_version"] == 1 and p["mode"] == "router"
              and p["credit"] == "B-Line, built on Niluthon's Xenithium"
              and p["api_base_url"] == "http://127.0.0.1:%d/v1" % rp
              and p["key_file_path"] == KEYFILE and p["waiting"] == 0 and p["gpus"] == [], p)
        names = sorted(c["name"] for c in p["copies"])
        check(S, "status: two named copies, urls point at the fakes",
              names == ["copy1", "copy2"]
              and sorted(c["url"] for c in p["copies"]) == sorted(["http://127.0.0.1:%d" % pa, "http://127.0.0.1:%d" % pb]),
              p["copies"])
        tps = [c["decode_tps"] for c in p["copies"]]
        check(S, "status: decode_tps plausible per copy and total sums",
              all(50 < t < 1000 for t in tps) and abs(p["total_decode_tps"] - sum(tps)) < 1e-9 and p["total_decode_tps"] > 100,
              (tps, p["total_decode_tps"]))
        c0 = p["copies"][0]
        check(S, "status: numeric metric fields present and in range",
              isinstance(c0["generation_tokens_total"], float) and c0["generation_tokens_total"] > 4096
              and c0["running"] >= 1 and c0["slots"] >= 8 and c0["kv_pool_tokens"] > 1048576
              and 0.09 < c0["kv_used_perc"] < 0.16 and c0["kv_used_tokens"] > 0,
              c0)
        check(S, "status: fake-absent fields are None, counters int",
              c0["prompt_tokens_total"] is None and c0["rss_gib"] is None and c0["prefix_hit_rate"] is None
              and c0["waiting"] is None and isinstance(c0["inflight"], int) and isinstance(c0["served"], int), c0)

    st, h, body = chat(rp, "hi")
    d = json.loads(body)
    check(S, "POST chat with key -> 200 passthrough, X-Backend consistent",
          st == 200 and h.get("x-backend") in ("alpha", "beta")
          and d["choices"][0]["message"]["content"] == "hello from " + h["x-backend"] and d["backend"] == h["x-backend"],
          (st, h, body[:200]))
    check(S, "POST chat without key -> 401", chat(rp, "hi", key=None)[0] == 401)
    check(S, "POST chat wrong key -> 401", chat(rp, "hi", key="nope")[0] == 401)

    st, _, body = req(rp, "GET", "/v1/models", key=KEY)
    check(S, "GET /v1/models with key -> passthrough", st == 200 and json.loads(body)["data"][0]["id"] == "qwen4-35b-a3b", (st, body[:120]))
    check(S, "GET /v1/models without key -> 401", req(rp, "GET", "/v1/models")[0] == 401)

    st1, h1, _ = chat(rp, "sticky-convo-AAA")
    st2, h2, _ = chat(rp, "sticky-convo-AAA")
    check(S, "stickiness: same conversation -> same copy", st1 == st2 == 200 and h1.get("x-backend") == h2.get("x-backend"), (h1, h2))
    seen = set()
    for msg in ("probe-c1", "probe-d2", "probe-e3", "probe-f4"):
        stx, hx, _ = chat(rp, msg)
        seen.add(hx.get("x-backend"))
    check(S, "stickiness: distinct conversations spread over both copies", seen == {"alpha", "beta"}, seen)

    st, h, lines, first, total = sse(rp, {"model": "qwen4-35b-a3b", "stream": True,
                                          "messages": [{"role": "user", "content": "stream please"}]})
    datas = [json.loads(l[len("data: "):]) for l in lines if l != "data: [DONE]"]
    check(S, "SSE passthrough: event-stream, 4 content deltas + [DONE], not buffered",
          st == 200 and h.get("content-type") == "text/event-stream" and len(lines) == 5 and lines[-1] == "data: [DONE]"
          and first is not None and first < total - 0.3, (st, h, lines, first, total))
    check(S, "SSE passthrough: content words w0..w3 and X-Backend",
          [d["choices"][0]["delta"]["content"] for d in datas] == ["w0 ", "w1 ", "w2 ", "w3 "]
          and h.get("x-backend") in ("alpha", "beta"), datas)

    st, h, body = req(rp, "OPTIONS", "/ui")
    check(S, "OPTIONS /ui -> 204 + Allow header", st == 204 and h.get("allow") == "GET, POST, HEAD, OPTIONS" and body == b"", (st, h))
    st, h, body = req(rp, "OPTIONS", "/v1/chat/completions")
    check(S, "OPTIONS /v1/... -> forwarded to fake, 204", st == 204, (st, h))

    st, _, body = req(rp, "GET", "/nope", key=KEY)
    e = json.loads(body)["error"]
    check(S, "GET /nope -> 404 envelope",
          st == 404 and e == {"message": "not found", "type": "NotFoundError", "code": 404}, (st, e))
    for path in ("/health", "/ping"):
        st, _, body = req(rp, "GET", path)
        check(S, "GET %s -> 200 {status: ok} without key" % path,
              st == 200 and json.loads(body) == {"status": "ok"}, (st, body))
    st, _, body = req(rp, "GET", "/router/status", key=KEY)
    d = json.loads(body)
    check(S, "GET /router/status (key) -> copies+waiting, one entry per backend",
          st == 200 and set(d) == {"copies", "waiting"} and len(d["copies"]) == 2
          and all(set(c) == {"url", "up", "inflight", "served", "last_error"} for c in d["copies"]), (st, d))
    check(S, "GET /router/status without key -> 401", req(rp, "GET", "/router/status")[0] == 401)

    auth = ("Authorization: Bearer " + KEY + "\r\n").encode()
    raw = raw_send(rp, b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n" + auth
                   + b"Transfer-Encoding: chunked\r\nContent-Type: application/json\r\n\r\n")
    st, _, body = parse_http(raw)
    e = json.loads(body)["error"]
    check(S, "raw: Transfer-Encoding -> 411 envelope",
          st == 411 and e == {"message": "send a Content-Length (chunked request bodies are not supported)",
                              "type": "invalid_request_error", "code": 411}, (st, e))
    for cl in (b"999999999", b"-5", b"abc"):
        raw = raw_send(rp, b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n" + auth
                       + b"Content-Length: " + cl + b"\r\nContent-Type: application/json\r\n\r\n")
        st, _, body = parse_http(raw)
        e = json.loads(body)["error"]
        check(S, "raw: Content-Length %s -> 413 envelope" % cl.decode(),
              st == 413 and e == {"message": "request body too large or length invalid",
                                  "type": "invalid_request_error", "code": 413}, (st, e))
    s = socket.create_connection(("127.0.0.1", rp), timeout=5)
    s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n" + auth
              + b"Content-Length: 100\r\nContent-Type: application/json\r\n\r\nhello")
    s.shutdown(socket.SHUT_WR)
    s.settimeout(5)
    buf = b""
    try:
        while True:
            b = s.recv(4096)
            if not b:
                break
            buf += b
    except socket.timeout:
        pass
    s.close()
    check(S, "raw: short body (CL > sent) -> no response, connection closed", buf == b"", buf[:80])

    # --no-ui: / and /ui become a plain 404
    pc, _ = fake("gamma")
    err2 = os.path.join(work, "router2.err")
    rc, _ = start_router([pc], extra=["--sysfs", "", "--no-ui"], errpath=err2)
    st0, _, body0 = req(rc, "GET", "/")
    check(S, "--no-ui: GET / -> 404 not found", st0 == 404 and json.loads(body0)["error"]["message"] == "not found", (st0, body0[:120]))
    st, _, body = req(rc, "GET", "/ui")
    e = json.loads(body)["error"]
    check(S, "--no-ui: GET /ui -> 404 not found", st == 404 and e["message"] == "not found", (st, e))
    st, _, body = chat(rc, "hi")
    check(S, "--no-ui: passthrough still works",
          st == 200 and json.loads(body)["choices"][0]["message"]["content"] == "hello from gamma", (st, body[:120]))

    # served-model routing through the router
    ps, _ = fake("served", extra=["--served", "modelA"])
    rs, _ = start_router([ps], extra=["--sysfs", ""])
    st, _, body = req(rs, "GET", "/v1/models", key=KEY)
    check(S, "router passes --served model id through /v1/models",
          st == 200 and json.loads(body)["data"][0]["id"] == "modelA", body[:120])
    st, _, body = chat(rs, "hi", model="modelB")
    e = json.loads(body)["error"]
    check(S, "router: wrong model -> 404 NotFoundError passthrough",
          st == 404 and e["message"] == "The model `modelB` does not exist." and e["type"] == "NotFoundError"
          and "code" not in e, (st, e))
    st, _, body = chat(rs, "hi", model="modelA")
    check(S, "router: right model -> 200", st == 200, st)

    # all copies down -> 502
    rd, _ = start_router([free_port(), free_port()], extra=["--sysfs", "", "--health-interval", "30", "--health-fails", "2"])
    try:
        st, _, body = chat(rd, "hi", timeout=15)
        e = json.loads(body)["error"]
        check(S, "all copies down -> 502 'the copies did not answer'",
              st == 502 and e == {"message": "the copies did not answer", "type": "server_error", "code": 502}, (st, e))
    except (OSError, http.client.HTTPException) as exc:
        check(S, "all copies down -> 502 'the copies did not answer'", False, repr(exc))

    # one dead backend (a port nothing listens on), health-fails 1 -> /health 503 then request 503 + Retry-After
    pdead = free_port()
    rr, _ = start_router([pdead], extra=["--sysfs", "", "--health-interval", "0.3", "--health-fails", "1"])
    up503 = poll(lambda: req(rr, "GET", "/health")[0] == 503, timeout=10)
    st, h, body = req(rr, "POST", "/v1/chat/completions", key=KEY,
                      body=json.dumps({"model": "qwen4-35b-a3b", "messages": [{"role": "user", "content": "hi"}]}).encode(),
                      headers={"Content-Type": "application/json"}, timeout=15)
    e = json.loads(body)["error"] if body else None
    check(S, "dead backend: /health -> 503 no healthy copy", up503 is True)
    check(S, "dead backend: POST -> 503 restart message + Retry-After",
          st == 503 and e == {"message": "no healthy copy; the supervisor is restarting them",
                              "type": "server_error", "code": 503} and h.get("retry-after") == "5", (st, e, h))

    # busy: max-inflight 1, slow fake holds a slot -> 429
    pslow, _ = fake("slow", extra=["--slow", "3"])
    rb, _ = start_router([pslow], extra=["--sysfs", "", "--max-inflight", "1", "--max-queue", "0", "--queue-timeout", "1"])
    res = {}

    def slow_post():
        try:
            res["r"] = chat(rb, "SLOW please", timeout=30)
        except Exception as exc:
            res["err"] = repr(exc)

    t = threading.Thread(target=slow_post, daemon=True)
    t.start()
    inflight = poll(lambda: (lambda p: p and p["copies"][0]["inflight"] == 1)(
        (lambda st: json.loads(st[2]) if st[0] == 200 else None)(req(rb, "GET", "/ui/api/status", key=KEY))), timeout=10)
    check(S, "busy: slow request shows inflight == 1", inflight is not None)
    st, h, body = chat(rb, "second please", timeout=10)
    e = json.loads(body)["error"] if body else None
    check(S, "busy: full queue -> 429 rate_limit_error + Retry-After",
          st == 429 and e == {"message": "all copies are full; try again shortly", "type": "rate_limit_error", "code": 429}
          and h.get("retry-after") == "5", (st, e, h))
    t.join(timeout=15)
    check(S, "busy: slow request eventually 200", res.get("r") and res["r"][0] == 200, res)
    st, _, _ = chat(rb, "after the slow one", timeout=10)
    check(S, "busy: next request after release -> 200", st == 200, st)

    # backend dies mid-request -> 502 not retried, last_error recorded
    pdie, fdie = fake("die")
    rdie, _ = start_router([pdie], extra=["--sysfs", "", "--health-interval", "30", "--health-fails", "2"])
    try:
        st, _, body = chat(rdie, "DIE now please", timeout=15)
        e = json.loads(body)["error"]
        check(S, "mid-request death -> 502 'the copy failed while answering; not retried'",
              st == 502 and e["message"] == "the copy failed while answering; not retried", (st, e))
    except (OSError, http.client.HTTPException) as exc:
        check(S, "mid-request death -> 502 envelope", False, repr(exc))
    st, _, body = req(rdie, "GET", "/ui/api/status", key=KEY)
    c = json.loads(body)["copies"][0]
    check(S, "mid-request death: copy down, last_error recorded (not a 'cut: ' prefix)",
          c["up"] is False and c["last_error"] and not c["last_error"].startswith("cut: "), c)
    rc_die = fdie.wait(timeout=5)
    check(S, "mid-request death: fake exited with code 1", rc_die == 1, rc_die)

    # startup guards
    dead = "http://127.0.0.1:9"
    rc, err = run_guard(ROUTER, ["--listen", "127.0.0.1:%d" % free_port(), "--key-file", KEYFILE])
    check(S, "guard: no --backend -> exit 2", rc == 2 and "at least one --backend" in err, (rc, err[-200:]))
    rc, err = run_guard(ROUTER, ["--listen", "127.0.0.1:%d" % free_port(), "--backend", dead])
    check(S, "guard: missing --key-file -> exit 2", rc == 2 and "--key-file (or --no-auth)" in err, (rc, err[-200:]))
    rc, err = run_guard(ROUTER, ["--listen", "127.0.0.1:%d" % free_port(), "--backend", dead,
                                 "--key-file", os.path.join(work, "no-such-key")])
    check(S, "guard: unreadable key file -> exit 1", rc == 1 and err.startswith("bline-router: cannot read the key file:"), (rc, err[-200:]))
    empty = os.path.join(work, "empty-key")
    open(empty, "w").close()
    rc, err = run_guard(ROUTER, ["--listen", "127.0.0.1:%d" % free_port(), "--backend", dead, "--key-file", empty])
    check(S, "guard: empty key file -> exit 1 exact message",
          rc == 1 and err.strip() == "bline-router: the key file is empty; refusing to start without the key", (rc, err[-200:]))
    rc, err = run_guard(ROUTER, ["--listen", "bad", "--backend", dead, "--key-file", KEYFILE])
    check(S, "guard: bad --listen -> exit 2 with usage hint", rc == 2 and "--listen HOST:PORT" in err, (rc, err[-200:]))
    rc, err = run_guard(ROUTER, ["--listen", "10.255.255.1:%d" % free_port(), "--backend", dead, "--no-auth"])
    check(S, "guard: --no-auth off loopback -> exit 2", rc == 2 and "--no-auth only on 127.0.0.1" in err, (rc, err[-200:]))


# -------------------------------------------------------------- section: single
def sec_single(work):
    S = "single"
    html_bytes = open(INDEX, "rb").read()
    pf, _ = fake("solo")
    err1 = os.path.join(work, "ui1.err")
    pu, _ = start_ui("http://127.0.0.1:%d" % pf, extra=["--sysfs", "", "--key-file", KEYFILE], errpath=err1)
    err = wait_line(err1)
    check(S, "startup stderr exact",
          err == "bline-ui: listening on http://127.0.0.1:%d -> http://127.0.0.1:%d (ui /ui)\n" % (pu, pf), repr(err))

    st, h, body = req(pu, "GET", "/")
    check(S, "GET / -> 302 redirect to /ui + security headers",
          st == 302 and h.get("location") == "/ui" and body == b""
          and h.get("content-security-policy") == LIB.CSP and h.get("cache-control") == "no-store", (st, h))
    st, h, body = req(pu, "GET", "/ui")
    check(S, "GET /ui -> 200 shell + security headers",
          st == 200 and body == html_bytes and h.get("content-type") == "text/html; charset=utf-8"
          and h.get("content-security-policy") == LIB.CSP and h.get("cache-control") == "no-store", (st, h))
    st, _, body = req(pu, "GET", "/ui/api/status")
    check(S, "status without key -> 401 (keyed mode)", st == 401, st)
    st, _, body = req(pu, "GET", "/ui/api/status", key=KEY)
    p = json.loads(body)
    check(S, "status: mode single, one copy named copy1, url == --backend",
          st == 200 and p["mode"] == "single" and p["api_base_url"] == "http://127.0.0.1:%d/v1" % pu
          and p["key_file_path"] == KEYFILE and len(p["copies"]) == 1
          and p["copies"][0]["name"] == "copy1" and p["copies"][0]["url"] == "http://127.0.0.1:%d" % pf
          and p["gpus"] == [], (st, p))
    tps = poll(lambda: (lambda p: p and p["copies"][0]["decode_tps"])(
        (lambda st: json.loads(st[2]) if st[0] == 200 else None)(req(pu, "GET", "/ui/api/status", key=KEY))), timeout=15)
    check(S, "status: decode_tps computed for the single copy", tps is not None and tps > 50, tps)
    st, h, body = chat(pu, "hi")
    check(S, "POST chat with key -> 200, X-Backend solo",
          st == 200 and h.get("x-backend") == "solo"
          and json.loads(body)["choices"][0]["message"]["content"] == "hello from solo", (st, h))
    check(S, "POST chat without key -> 401", chat(pu, "hi", key=None)[0] == 401)
    st, _, body = req(pu, "GET", "/health")
    check(S, "GET /health -> 200 {status: ok}", st == 200 and json.loads(body) == {"status": "ok"}, (st, body))
    st, _, body = req(pu, "GET", "/router/status", key=KEY)
    check(S, "GET /router/status -> one copy", st == 200 and len(json.loads(body)["copies"]) == 1, st)

    # no-key mode on loopback (the proxy forwards the client's own Authorization,
    # so the open-mode instance is tested against a backend that needs no key)
    pf2, _ = fake("solo2", key=False)
    pu2, _ = start_ui("http://127.0.0.1:%d" % pf2, extra=["--sysfs", ""])
    st, _, body = chat(pu2, "hi", key=None)
    check(S, "no --key-file: POST without key -> 200", st == 200, st)
    st, _, body = req(pu2, "GET", "/ui/api/status")
    p = json.loads(body)
    check(S, "no --key-file: status open on loopback, key_file_path null",
          st == 200 and p["key_file_path"] is None and p["mode"] == "single", (st, p.get("key_file_path")))

    # --no-ui
    pf3, _ = fake("solo3", key=False)
    pu3, _ = start_ui("http://127.0.0.1:%d" % pf3, extra=["--sysfs", "", "--no-ui"])
    st0, _, _ = req(pu3, "GET", "/")
    check(S, "--no-ui: GET / -> 404", st0 == 404, st0)
    st, _, body = req(pu3, "GET", "/ui")
    check(S, "--no-ui: GET /ui -> 404", st == 404, st)
    st, _, body = chat(pu3, "hi", key=None)
    check(S, "--no-ui: passthrough still works", st == 200, st)

    # guards (all die before binding)
    dead = "http://127.0.0.1:9"
    lp = free_port()
    rc, err = run_guard(BLINE_UI, ["--listen", "10.255.255.1:%d" % lp, "--backend", dead])
    check(S, "guard: non-loopback without --key-file -> exit 2 exact refusal",
          rc == 2 and err == "bline-ui: refusing to start on 10.255.255.1:%d without --key-file: "
                             "the port would be open to the network\n" % lp, (rc, err[-200:]))
    rc, err = run_guard(BLINE_UI, ["--listen", "127.0.0.1:%d" % free_port(), "--backend", dead,
                                   "--key-file", os.path.join(work, "no-such-key")])
    check(S, "guard: unreadable key file -> exit 1", rc == 1 and err.startswith("bline-ui: cannot read the key file:"), (rc, err[-200:]))
    empty = os.path.join(work, "empty-key-ui")
    open(empty, "w").close()
    rc, err = run_guard(BLINE_UI, ["--listen", "127.0.0.1:%d" % free_port(), "--backend", dead, "--key-file", empty])
    check(S, "guard: empty key file -> exit 1 exact message",
          rc == 1 and err.strip() == "bline-ui: the key file is empty; refusing to start without the key", (rc, err[-200:]))
    for bad in ("127.0.0.1", "127.0.0.1:abc"):
        rc, err = run_guard(BLINE_UI, ["--listen", bad, "--backend", dead])
        check(S, "guard: bad --listen %r -> exit 2 with usage hint" % bad,
              rc == 2 and "--listen HOST:PORT" in err, (rc, err[-200:]))


# ------------------------------------------------------------- section: backend
def sec_backend(work):
    S = "backend"
    bf, _ = fake("fakesrv")

    st, h, body = req(bf, "GET", "/health")
    check(S, "GET /health: no auth, 200 {ok: true}, X-Backend",
          st == 200 and json.loads(body) == {"ok": True} and h.get("x-backend") == "fakesrv", (st, h, body))
    st, h, body = req(bf, "GET", "/metrics")
    metrics = LIB.parse_prometheus(body.decode())
    check(S, "GET /metrics: prometheus text, 6 metric keys, no auth",
          st == 200 and h.get("content-type", "").startswith("text/plain")
          and set(metrics) == {"vllm:num_requests_running", "vllm:kv_cache_usage_perc", "xenithium:kv_pool_tokens",
                               "xenithium:kv_used_tokens", "vllm:generation_tokens_total", "xenithium:request_slots"},
          (st, h, sorted(metrics)))
    check(S, "metrics values in plausible ranges",
          metrics["vllm:num_requests_running"] > 1 and metrics["vllm:generation_tokens_total"] > 4096
          and metrics["xenithium:kv_pool_tokens"] > 1048576 and metrics["xenithium:kv_used_tokens"] > 0
          and metrics["xenithium:request_slots"] > 8
          and 0.09 < metrics["vllm:kv_cache_usage_perc"] < 0.16, metrics)
    ok, scraped = LIB.scrape_copy_metrics("127.0.0.1", bf)
    check(S, "scrape_copy_metrics sees the same keys", ok and set(scraped) == set(metrics), (ok, sorted(scraped)))

    st, _, body = req(bf, "GET", "/v1/models")
    check(S, "GET /v1/models without key -> 401 flat", st == 401 and json.loads(body) == {"error": "unauthorized"}, (st, body))
    st, _, body = req(bf, "GET", "/v1/models", key=KEY)
    d = json.loads(body)
    check(S, "GET /v1/models with key -> id + owned_by", st == 200
          and d["data"][0]["id"] == "qwen4-35b-a3b" and d["data"][0]["owned_by"] == "fakesrv", (st, d))
    st, h, body = req(bf, "HEAD", "/v1/models")
    check(S, "HEAD /v1/models without key -> 401", st == 401, st)
    st, h, body = req(bf, "HEAD", "/v1/models", key=KEY)
    check(S, "HEAD /v1/models with key -> 200, Content-Length > 0, empty body",
          st == 200 and int(h.get("content-length", "0")) > 0 and body == b"", (st, h, body))

    check(S, "POST without key -> 401 flat", chat(bf, "hi", key=None)[0] == 401)
    check(S, "POST wrong key -> 401 flat",
          chat(bf, "hi", key="nope")[0] == 401)
    st, h, body = chat(bf, "hi")
    check(S, "POST with key -> 200 hello from NAME",
          st == 200 and json.loads(body)["choices"][0]["message"]["content"] == "hello from fakesrv", (st, body[:120]))
    st, h, body = req(bf, "OPTIONS", "/v1/chat/completions")
    check(S, "OPTIONS any path -> 204, no auth needed", st == 204 and body == b"", (st, h))
    st, _, body = req(bf, "GET", "/unknown", key=KEY)
    check(S, "unknown GET with key -> 404 flat", st == 404 and json.loads(body) == {"error": "nf"}, (st, body))

    # SSE shapes
    st, _, lines, _, _ = sse(bf, {"model": "qwen4-35b-a3b", "stream": True,
                                  "messages": [{"role": "user", "content": "plain"}]})
    datas = [json.loads(l[len("data: "):]) for l in lines if l != "data: [DONE]"]
    check(S, "SSE plain: 4 content deltas + [DONE], no reasoning, no usage chunk",
          st == 200 and len(lines) == 5 and lines[-1] == "data: [DONE]"
          and [d["choices"][0]["delta"]["content"] for d in datas] == ["w0 ", "w1 ", "w2 ", "w3 "], lines)
    st, _, lines, _, _ = sse(bf, {"model": "qwen4-35b-a3b", "stream": True,
                                  "stream_options": {"include_usage": True},
                                  "messages": [{"role": "user", "content": "plain"}]})
    datas = [json.loads(l[len("data: "):]) for l in lines if l != "data: [DONE]"]
    usage = datas[-1].get("usage")
    check(S, "SSE + include_usage (no THINK): usage 32/12/44",
          st == 200 and len(datas) == 5 and usage == {"prompt_tokens": 32, "completion_tokens": 12, "total_tokens": 44}
          and all("reasoning" not in (d["choices"][0]["delta"] if d["choices"] else {}) for d in datas), (st, lines))
    st, _, lines, _, _ = sse(bf, {"model": "qwen4-35b-a3b", "stream": True,
                                  "stream_options": {"include_usage": True},
                                  "messages": [{"role": "user", "content": "THINK about it"}]})
    datas = [json.loads(l[len("data: "):]) for l in lines if l != "data: [DONE]"]
    reasons = [d["choices"][0]["delta"]["reasoning"] for d in datas if d["choices"] and "reasoning" in d["choices"][0]["delta"]]
    usage = datas[-1].get("usage")
    check(S, "SSE THINK + usage: 4 reasoning words, usage 32/16/48",
          st == 200 and reasons == ["thin", "king ", "about ", "this "]
          and usage == {"prompt_tokens": 32, "completion_tokens": 16, "total_tokens": 48}, (st, reasons, usage))

    # mstate: a completed usage stream bumps the generation counter beyond the ramp
    st0, _, b0 = req(bf, "GET", "/metrics")
    g0 = LIB.parse_prometheus(b0.decode())[LIB.GENERATION_METRIC]
    t0 = time.monotonic()
    sse(bf, {"model": "qwen4-35b-a3b", "stream": True, "stream_options": {"include_usage": True},
             "messages": [{"role": "user", "content": "plain"}]})
    st1, _, b1 = req(bf, "GET", "/metrics")
    dt = time.monotonic() - t0
    g1 = LIB.parse_prometheus(b1.decode())[LIB.GENERATION_METRIC]
    check(S, "metrics counter jumps by the usage tokens after a streamed completion",
          (g1 - g0) - 300.0 * dt >= 8.0, (g1 - g0, dt))

    # slow copy timing
    pslow, _ = fake("slowsrv", extra=["--slow", "0.6"])
    t0 = time.time()
    st, _, body = chat(pslow, "SLOW please", timeout=15)
    slow_dt = time.time() - t0
    t0 = time.time()
    st2, _, _ = chat(pslow, "quick please", timeout=15)
    fast_dt = time.time() - t0
    check(S, "SLOW marker holds the response; non-SLOW is fast",
          st == 200 and slow_dt >= 0.5 and st2 == 200 and fast_dt < 0.4, (slow_dt, fast_dt))

    # --served model override
    pm, _ = fake("servedsrv", extra=["--served", "modelA"])
    st, _, body = req(pm, "GET", "/v1/models", key=KEY)
    check(S, "--served: /v1/models id is the override", st == 200 and json.loads(body)["data"][0]["id"] == "modelA", body[:120])
    st, _, body = chat(pm, "hi", model="other")
    e = json.loads(body)["error"]
    check(S, "--served: wrong model -> 404 envelope without 'code'",
          st == 404 and e == {"message": "The model `other` does not exist.", "type": "NotFoundError"}, (st, e))
    st, _, _ = chat(pm, "hi", model="modelA")
    check(S, "--served: right model -> 200", st == 200, st)
    d = {"messages": [{"role": "user", "content": "hi"}]}
    st, _, body = req(pm, "POST", "/v1/chat/completions", key=KEY, body=json.dumps(d).encode(),
                      headers={"Content-Type": "application/json"})
    check(S, "--served: request without model field -> 200", st == 200, st)
    st, _, body = req(pm, "GET", "/metrics")
    check(S, "--served: metrics carry model_name=modelA",
          b'model_name="modelA"' in body, body[:200])

    # DIE: the fake exits(1) mid-request
    die_port, die_proc = fake("diesrv")
    try:
        chat(die_port, "DIE now please", timeout=15)
        died = False
    except (OSError, http.client.HTTPException):
        died = True
    rc = die_proc.wait(timeout=5)
    try:
        s = socket.create_connection(("127.0.0.1", die_port), timeout=0.5)
        s.close()
        port_freed = False
    except OSError:
        port_freed = True
    check(S, "DIE: client sees a connection error, fake exits 1, port released",
          died and rc == 1 and port_freed, (died, rc, port_freed))


# ------------------------------------------------------------- section: auditor
def sec_auditor(work):
    S = "auditor"
    html_bytes = open(INDEX, "rb").read()
    html = html_bytes.decode("utf-8")
    theme_js = open(THEME_JS, encoding="utf-8").read()
    app_js = open(APP_JS, encoding="utf-8").read()
    agent_js = open(AGENT_JS, encoding="utf-8").read()
    agent_web_js = open(AGENT_WEB_JS, encoding="utf-8").read()
    chat_js = open(CHAT_JS, encoding="utf-8").read()
    all_js = theme_js + "\n" + app_js + "\n" + agent_js + "\n" + agent_web_js + "\n" + chat_js
    all_src = html + "\n" + all_js

    # the one http string allowed is the SVG namespace NAME the charts pass to createElementNS (an identifier, never fetched)
    svg_ns = 'var SVG_NS = "http://www.w3.org/2000/svg";'
    check(S, "no external URLs (http/https) across index.html + JS assets; SVG namespace only in its one constant",
          not re.search(r"https?://", all_src.replace(svg_ns, "")) and all_src.count("http://www.w3.org/2000/svg") == 1)
    # Strip comments before checking tags
    code_html = re.sub(r"<!--.*?-->", " ", html, flags=re.S)
    script_tags = re.findall(r"<script\b([^>]*)>([\s\S]*?)</script>", code_html, flags=re.I)
    script_srcs = [re.search(r'\bsrc="([^"]+)"', attrs).group(1) for attrs, _ in script_tags if re.search(r'\bsrc="([^"]+)"', attrs)]
    check(S, "zero inline <script> tags (strict script-src 'self'); only allow-listed /ui/assets/*.js scripts",
          len(script_tags) == 5 and len(script_srcs) == 5
          and all(body.strip() == "" for _, body in script_tags)
          and script_srcs == ["/ui/assets/theme.js", "/ui/assets/app.js", "/ui/assets/agent.js",
                              "/ui/assets/agent-web.js", "/ui/assets/chat.js"]
          and all(s.split("/")[-1] in LIB.UI_ASSET_ALLOWLIST for s in script_srcs),
          (len(script_tags), script_srcs))
    check(S, "no <link href=...>", not re.search(r"<link[^>]*\bhref\s*=", html))
    check(S, "no inline on*= event handlers in HTML", not re.search(r"\son[a-z]+\s*=", code_html, flags=re.I))
    check(S, "style tags balanced", len(re.findall(r"<style\b", code_html)) == len(re.findall(r"</style>", code_html)))
    code_js = re.sub(r"/\*.*?\*/", " ", all_js, flags=re.S)
    check(S, "no eval( or new Function( across HTML + JS", not re.search(r"\b(eval|Function)\s*\(", code_js) and not re.search(r"\beval\s*\(", html))
    check(S, "no HTML sinks (innerHTML, outerHTML, insertAdjacentHTML, document.write, DOMParser, srcdoc)",
          not re.search(r"\b(innerHTML|outerHTML|insertAdjacentHTML|DOMParser|srcdoc|createContextualFragment)\b", code_js)
          and not re.search(r"\bdocument\.write\s*\(", code_js))
    check(S, "html well-formed enough", b"<html" in html_bytes.lower() and b"</html>" in html_bytes.lower())
    code_src = code_html + "\n" + code_js
    bad = [ln for ln in code_src.splitlines() if "localStorage" in ln and "bline_theme" not in ln]
    check(S, "every localStorage reference uses only bline_theme", not bad, bad[:3])
    key_in_ls = [ln for ln in code_src.splitlines() if "localStorage" in ln and "bline_api_key" in ln]
    check(S, "API key never touches localStorage", not key_in_ls, key_in_ls[:3])
    bad = [ln for ln in code_src.splitlines() if "sessionStorage" in ln and "bline_api_key" not in ln]
    check(S, "every sessionStorage reference uses bline_api_key", not bad, bad[:3])
    check(S, "chat.js never touches localStorage or sessionStorage directly",
          "localStorage" not in re.sub(r"/\*.*?\*/", " ", chat_js, flags=re.S)
          and "sessionStorage" not in re.sub(r"/\*.*?\*/", " ", chat_js, flags=re.S))
    agent_code = re.sub(r"/\*.*?\*/", " ", agent_js, flags=re.S)
    check(S, "agent.js never touches localStorage or sessionStorage directly",
          "localStorage" not in agent_code and "sessionStorage" not in agent_code)
    check(S, "agent.js has zero external URLs, zero eval/Function, zero HTML sinks",
          not re.search(r"https?://", agent_js)
          and not re.search(r"\b(eval|Function)\s*\(", agent_code)
          and not re.search(r"\b(innerHTML|outerHTML|insertAdjacentHTML|DOMParser|srcdoc|document\.write)\b", agent_code))
    agent_web_code = re.sub(r"/\*.*?\*/", " ", agent_web_js, flags=re.S)
    check(S, "agent-web.js never touches localStorage or sessionStorage directly",
          "localStorage" not in agent_web_code and "sessionStorage" not in agent_web_code)
    check(S, "agent-web.js has zero external URLs, zero eval/Function, zero HTML sinks",
          not re.search(r"https?://", agent_web_js)
          and not re.search(r"\b(eval|Function)\s*\(", agent_web_code)
          and not re.search(r"\b(innerHTML|outerHTML|insertAdjacentHTML|DOMParser|srcdoc|document\.write)\b", agent_web_code))
    m = re.search(r'<meta\s+name="viewport"\s+content="([^"]*)"', html)
    check(S, "viewport meta present with width=device-width", m is not None and "width=device-width" in m.group(1), m)
    calls = re.findall(r"(?:fetch|fetchFn)\(\s*([A-Za-z_][\w.]*)", code_js)
    check(S, "every fetch()/fetchFn() root across all five JS assets is an END_* constant",
          len(calls) >= 15 and all(c.startswith("END_") for c in calls), calls)
    check(S, "fetch roots are exactly the fifteen END_* constants",
          set(calls) == {"END_MODELS", "END_CHAT", "END_STATUS", "END_HEALTH", "END_PICKER",
                         "END_BENCH", "END_METRICS", "END_CHATS", "END_MEDIA", "END_PRESETS",
                         "END_AGENT_CONFIG", "END_AGENT_TURN", "END_AGENT_APPROVE", "END_AGENT_STOP",
                         "END_SKILLS"},
          sorted(set(calls)))
    for const, val in (("END_MODELS", '"/v1/models"'), ("END_CHAT", '"/v1/chat/completions"'),
                       ("END_STATUS", '"/ui/api/status"'), ("END_PICKER", '"/ui/api/models"'),
                       ("END_HEALTH", '"/health"'), ("END_BENCH", '"/ui/api/bench"'),
                       ("END_METRICS", '"/ui/api/metrics"'), ("END_CHATS", '"/ui/api/chats"'),
                       ("END_MEDIA", '"/ui/api/media"'), ("END_PRESETS", '"/ui/api/presets"'),
                       ("END_AGENT_CONFIG", '"/ui/api/agent/config"'), ("END_AGENT_TURN", '"/ui/api/agent/turn"'),
                       ("END_AGENT_APPROVE", '"/ui/api/agent/approve"'), ("END_AGENT_STOP", '"/ui/api/agent/stop"'),
                       ("END_SKILLS", '"/ui/api/skills"')):
        check(S, "constant %s is root-relative %s" % (const, val),
              ("var %s = %s;" % (const, val)) in all_js)
    check(S, "credit footer present", "B-Line, built on Niluthon's Xenithium" in html)
    check(S, "shell and JS assets never embed the API key", KEY not in all_src)

    check(S, "Benchmark tab: a tab button and its panel, wired into TAB_IDS",
          'id="tab-bench"' in html and 'id="panel-bench"' in html and '"bench"]' in app_js)
    check(S, "Benchmark tab: the page can only POST start or stop (no suite, url or flag from the browser)",
          "action: action" in app_js and re.search(r'benchAction\("start"\)', app_js) is not None
          and re.search(r'benchAction\("stop"\)', app_js) is not None and "--suite" not in all_src)
    check(S, "Web UI polish: no leaked dev TODO text, no catch-22 lock hint, no wrong below/above strings",
          "lands in a later subtask" not in all_src
          and "Setup tab once you are in" not in all_src
          and "key_file_path below" not in all_src
          and "last lines are above" not in all_src
          and "~/.local/share/bline/api-key" in html
          and "cat ~/.local/share/bline/api-key" in html
          and 'label: "B-Line installer"' in app_js
          and 'label: "B-Line Qwen4"' not in all_src)
    check(S, "Chat Core & Attachment controls: sidebar, search, presets, system prompt, sampling, context meter, export/import, attachments, vision note, lightbox, agent slot",
          all(x in html for x in (
              'id="chat-sidebar"', 'id="chat-list"', 'id="new-chat-btn"', 'id="chat-search-input"',
              'id="clear-history-btn"', 'id="ctx-meter"', 'id="chat-settings-panel"', 'id="preset-select"',
              'id="system-prompt-input"', 'id="param-temperature"', 'id="param-top-p"', 'id="param-max-tokens"',
              'id="export-md-btn"', 'id="export-json-btn"', 'id="import-chat-btn"', 'id="agent-composer-slot"',
              'id="composer-hint"', 'id="chat-composer"', 'id="attach-file-btn"', 'id="file-input"',
              'id="attach-btn"', 'id="image-input"', 'id="vision-note"', 'id="img-lightbox"'
          )) and "Ctrl+Enter to send" in html and "XEN_VISION=1" in html
          and 'accept="image/png,image/jpeg,image/webp"' in html and "image/gif" not in html
          and 'id="thinking-chk"' not in html and '<option value="minimal">' not in html)
    check(S, "Setup tab: points to Connect your tools (docs/connect.md) with key-file guidance and no external URLs",
          'id="setup-connect-note"' in html and "docs/connect.md" in html and "Connect your tools" in html)


FAKE_BENCH = r"""#!/usr/bin/env python3
# a stand-in xenithium-bench for test-ui.py: records its argv and the key it got, prints progress, writes a run.
# Its control file (beside FAKE_BENCH_ARGV, read at start): {"sleep": seconds per step, "fail": true}.
import json, os, sys, time
a = sys.argv[1:]
ctl_path = os.path.join(os.path.dirname(os.environ["FAKE_BENCH_ARGV"]), "fake-bench.ctl")
ctl = json.load(open(ctl_path)) if os.path.exists(ctl_path) else {}
out = a[a.index("--out") + 1]; tag = a[a.index("--name") + 1]
with open(os.environ["FAKE_BENCH_ARGV"], "w") as f:
    json.dump({"argv": a, "key": os.environ.get("XEN_BENCH_API_KEY"), "openai": os.environ.get("OPENAI_API_KEY")}, f)
print("xenithium-bench: http://x/v1, model m; suite quick -> " + out, flush=True)
print("sending with key " + str(os.environ.get("XEN_BENCH_API_KEY")), flush=True)
for i in range(3):
    print("decode pass %d" % i, flush=True)
    time.sleep(float(ctl.get("sleep", 0.2)))
if ctl.get("fail"):
    print("error: the endpoint went away", flush=True); sys.exit(3)
d = os.path.join(out, time.strftime("%Y%m%d-%H%M%S") + "-" + tag)
os.makedirs(d, exist_ok=True)
json.dump({"tool": "xenithium-bench", "env": {"model": "qwen4-35b-a3b", "timestamp": "2026-12-12T10:00:00", "notes": {"server_cmd": "/home/someone/secret-path"},
           "host": "box"}, "config": {"suite": "quick", "corpus": "generic"},
           "summary": {"decode_tps": 321.5, "decode_mix": "benchmark", "decode_mixes": [{"mix": "benchmark", "decode_tps": 321.5}, {"mix": "agentic", "decode_tps": 300.25}],
                       "decode_by_category": [{"category": "code", "decode_tps": 402.0}], "concurrency": [{"streams": "1", "total_tps": 310}, {"streams": "4", "total_tps": 690}],
                       "prefill": [{"depth": "32,000", "prefill_tps": 7100, "ttft_ms": 4500}], "deep_decode": [{"depth": "32,000", "decode_tps": 250, "ttft_ms": 4700}],
                       "peak_total_tps": 690, "best_tokens_per_joule": 1.75, "quality_pct": 97.1, "quality_misses": [{"item": "x", "got": "/etc/passwd"}]}},
          open(os.path.join(d, "results.json"), "w"))
print("done", flush=True)
"""


def sec_bench(work):
    S = "bench"
    fb = os.path.join(work, "fake-bench")
    with open(fb, "w") as f:
        f.write(FAKE_BENCH)
    os.chmod(fb, 0o755)
    argv_file = os.path.join(work, "fake-bench-argv.json")
    os.environ["FAKE_BENCH_ARGV"] = argv_file
    os.environ["OPENAI_API_KEY"] = "sk-not-for-the-bench"
    runs = os.path.join(work, "bench-runs")
    ctl = os.path.join(work, "fake-bench.ctl")

    def control(**kw):
        with open(ctl, "w") as f:
            json.dump(kw, f)

    # the library alone
    summ = LIB.bench_summary({"tool": "xenithium-bench", "env": {"model": "m", "notes": {"k": "/secret"}, "endpoint": "http://h/v1"},
                              "config": {"suite": "quick"}, "summary": {"decode_tps": 300.5, "concurrency": [{"streams": "4", "total_tps": 600}],
                                                                       "quality_misses": [{"got": "/etc/passwd"}]}})
    check(S, "bench_summary: headline numbers kept", summ["decode_tps"] == 300.5 and summ["concurrency"] == [{"streams": "4", "total_tps": 600.0}], summ)
    flat = json.dumps(summ)
    check(S, "bench_summary: notes, endpoint and quality misses are not passed on", "/secret" not in flat and "http://h" not in flat and "/etc/passwd" not in flat, flat)
    check(S, "bench_summary: not a xenithium-bench run -> None", LIB.bench_summary({"tool": "other"}) is None and LIB.bench_summary([]) is None)
    br = LIB.BenchRunner(os.path.join(work, "no-such-bench"), runs, "http://127.0.0.1:1/v1", KEY)
    st, p = br.start()
    check(S, "runner: no benchmark binary -> 503 naming the build command", st == 503 and "build-host.sh xenithium-bench" in p["error"]["message"], (st, p))
    check(S, "runner: status says available false, state idle", br.status()["available"] is False and br.status()["state"] == "idle")

    # through the router (keyed)
    pf, _ = fake("bench-copy")
    rp, _ = start_router([pf], extra=["--bench-bin", fb, "--bench-runs", runs])
    st, _, _ = req(rp, "GET", "/ui/api/bench")
    check(S, "router: GET /ui/api/bench without key -> 401", st == 401, st)
    st, _, _ = req(rp, "POST", "/ui/api/bench", body=b'{"action":"start"}', headers={"Content-Type": "application/json"})
    check(S, "router: POST start without key -> 401 (nothing started)", st == 401 and not os.path.exists(argv_file), st)
    st, h, body = req(rp, "GET", "/ui/api/bench", key=KEY)
    p = json.loads(body)
    check(S, "router: GET (key) -> idle, available, quick suite, the UI security headers",
          st == 200 and p["state"] == "idle" and p["available"] is True and p["suite"] == "quick" and h.get("content-security-policy") == LIB.CSP, (st, p))
    for bad in (b'{"action":"rm -rf"}', b'not json', b'{"suite":"full"}'):
        st, _, _ = req(rp, "POST", "/ui/api/bench", key=KEY, body=bad, headers={"Content-Type": "application/json"})
        check(S, "router: POST %r -> 400" % bad[:20], st == 400, st)
    st, _, _ = req(rp, "POST", "/ui/api/bench", key=KEY, body=b"x" * 5000, headers={"Content-Type": "application/json"})
    check(S, "router: POST body over 4 KiB -> 400", st == 400, st)
    control(sleep=0.4)
    st, _, body = req(rp, "POST", "/ui/api/bench", key=KEY, body=b'{"action":"start"}', headers={"Content-Type": "application/json"})
    check(S, "router: POST start (key) -> 202 running", st == 202 and json.loads(body)["state"] == "running", (st, body))
    st, _, body = req(rp, "POST", "/ui/api/bench", key=KEY, body=b'{"action":"start"}', headers={"Content-Type": "application/json"})
    check(S, "router: a second start while one runs -> 409", st == 409, (st, body))
    p = poll(lambda: (lambda d: d if d["state"] == "running" and d["log"] else None)(json.loads(req(rp, "GET", "/ui/api/bench", key=KEY)[2])), timeout=10)
    check(S, "router: running state shows the log tail", p is not None and any("decode pass" in l for l in p["log"]), p)
    p = poll(lambda: (lambda d: d if d["state"] != "running" else None)(json.loads(req(rp, "GET", "/ui/api/bench", key=KEY)[2])), timeout=20)
    check(S, "router: the run finishes -> done, exit 0", p is not None and p["state"] == "done" and p["exit_code"] == 0, p)
    flat = json.dumps(p)
    check(S, "router: the key never reaches the page (log line redacted to (hidden))", KEY not in flat and any("(hidden)" in l for l in p["log"]), p["log"] if p else None)
    check(S, "router: results whitelisted: decode 321.5, mixes, 1 / 4 users, prefill 32K, quality; no notes or paths",
          p and p["result"]["decode_tps"] == 321.5 and len(p["result"]["decode_mixes"]) == 2 and p["result"]["concurrency"][1]["total_tps"] == 690.0
          and p["result"]["prefill"][0]["depth"] == "32,000" and p["result"]["quality_pct"] == 97.1 and "/home/someone" not in flat and "/etc/passwd" not in flat
          and p["run"].endswith("-ui-quick"), p)
    a = json.load(open(argv_file))
    check(S, "the benchmark: argv = run --url <this port>/v1 --suite quick --name ui-quick --out <runs>, no key in it",
          a["argv"] == ["run", "--url", "http://127.0.0.1:%d/v1" % rp, "--suite", "quick", "--name", "ui-quick", "--out", runs] and KEY not in " ".join(a["argv"]), a)
    check(S, "the benchmark: the key only in XEN_BENCH_API_KEY; OPENAI_API_KEY not passed on", a["key"] == KEY and a["openai"] is None, a)
    check(S, "the runs folder is private (0700) and the log file 0600",
          (os.stat(runs).st_mode & 0o777) == 0o700 and all((os.stat(os.path.join(runs, n)).st_mode & 0o777) == 0o600 for n in os.listdir(runs) if n.endswith(".log")))
    # stop a long run
    control(sleep=5)
    os.remove(argv_file)
    st, _, _ = req(rp, "POST", "/ui/api/bench", key=KEY, body=b'{"action":"start"}', headers={"Content-Type": "application/json"})
    poll(lambda: os.path.exists(argv_file), timeout=10)
    st, _, body = req(rp, "POST", "/ui/api/bench", key=KEY, body=b'{"action":"stop"}', headers={"Content-Type": "application/json"})
    p = json.loads(req(rp, "GET", "/ui/api/bench", key=KEY)[2])
    check(S, "router: POST stop -> 200, state stopped", st == 200 and p["state"] == "stopped", (st, p))
    st, _, _ = req(rp, "POST", "/ui/api/bench", key=KEY, body=b'{"action":"stop"}', headers={"Content-Type": "application/json"})
    check(S, "router: stop with nothing running -> 409", st == 409, st)
    # a failing run
    control(sleep=0.05, fail=True)
    req(rp, "POST", "/ui/api/bench", key=KEY, body=b'{"action":"start"}', headers={"Content-Type": "application/json"})
    p = poll(lambda: (lambda d: d if d["state"] != "running" else None)(json.loads(req(rp, "GET", "/ui/api/bench", key=KEY)[2])), timeout=20)
    check(S, "router: a failing run -> failed, its exit code and last line, no stale result shown",
          p and p["state"] == "failed" and p["exit_code"] == 3 and any("went away" in l for l in p["log"]) and p["result"] is None, p)

    # the single-copy UI has the same route; --no-ui has none
    control(sleep=0.05)
    pu, _ = start_ui("http://127.0.0.1:%d" % pf, extra=["--sysfs", "", "--key-file", KEYFILE, "--bench-bin", fb, "--bench-runs", runs])
    st, _, body = req(pu, "GET", "/ui/api/bench", key=KEY)
    p = json.loads(body)
    check(S, "single: GET (key) -> the latest finished ui-quick run of the runs folder", st == 200 and p["state"] == "idle" and p["result"] and p["result"]["decode_tps"] == 321.5, (st, p))
    check(S, "single: GET without key -> 401", req(pu, "GET", "/ui/api/bench")[0] == 401)
    st, _, body = req(pu, "POST", "/ui/api/bench", key=KEY, body=b'{"action":"start"}', headers={"Content-Type": "application/json"})
    poll(lambda: json.loads(req(pu, "GET", "/ui/api/bench", key=KEY)[2])["state"] != "running", timeout=20)
    a = json.load(open(argv_file))
    check(S, "single: the benchmark measures the UI port itself", st == 202 and a["argv"][2] == "http://127.0.0.1:%d/v1" % pu, (st, a))
    rp2, _ = start_router([pf], extra=["--no-ui", "--bench-bin", fb])
    check(S, "--no-ui: /ui/api/bench -> 404", req(rp2, "GET", "/ui/api/bench", key=KEY)[0] == 404)
    os.environ.pop("OPENAI_API_KEY", None)


# ------------------------------------------------------------- section: metrics
def make_live_sysfs(root, cards):
    """A fake xe sysfs with what the Metrics tab reads: hwmon (name, power1_cap, energy1 'card', a pkg temp) and the
    gt0 clock / idle files. cards = [(n, bdf)]. Returns {n: device dir}."""
    devs = {}
    for n, bdf in cards:
        dev = os.path.join(root, "pci", bdf)
        hw = os.path.join(dev, "hwmon", "hwmon2")
        for d in (hw, os.path.join(dev, "tile0", "gt0", "freq0"), os.path.join(dev, "tile0", "gt0", "gtidle"),
                  os.path.join(root, "class", "drm", "card%d" % n)):
            os.makedirs(d, exist_ok=True)
        os.symlink(dev, os.path.join(root, "class", "drm", "card%d" % n, "device"))
        for fn_, v in (("name", "xe"), ("power1_cap", "275000000"), ("energy1_label", "card"), ("energy1_input", "1000000"),
                       ("temp1_label", "pkg"), ("temp1_input", "61000")):
            with open(os.path.join(hw, fn_), "w") as f:
                f.write(v + "\n")
        for rel, v in (("tile0/gt0/freq0/act_freq", "2400"), ("tile0/gt0/freq0/rp0_freq", "2800"),
                       ("tile0/gt0/gtidle/idle_residency_ms", "5000")):
            with open(os.path.join(dev, rel), "w") as f:
                f.write(v + "\n")
        devs[n] = dev
    return devs


def put(path, v):
    with open(path, "w") as f:
        f.write(str(v) + "\n")


def make_fake_proc(root, fds):
    """fds = [(pid, fd, target, fdinfo text or None)]: /proc/<pid>/fd/<fd> -> target, /proc/<pid>/fdinfo/<fd>."""
    for pid, fd, target, info in fds:
        os.makedirs(os.path.join(root, str(pid), "fd"), exist_ok=True)
        os.makedirs(os.path.join(root, str(pid), "fdinfo"), exist_ok=True)
        os.symlink(target, os.path.join(root, str(pid), "fd", str(fd)))
        if info is not None:
            with open(os.path.join(root, str(pid), "fdinfo", str(fd)), "w") as f:
                f.write(info)


def fdinfo(pdev, client, **mem):
    return "pos:\t0\nflags:\t02100002\ndrm-driver:\txe\ndrm-pdev:\t%s\ndrm-client-id:\t%s\n%s" % (
        pdev, client, "".join("drm-%s:\t%s\n" % (k.replace("_", "-"), v) for k, v in mem.items()))


def proc_threads(pid):
    try:
        for ln in open("/proc/%d/status" % pid):
            if ln.startswith("Threads:"):
                return int(ln.split()[1])
    except OSError:
        return None
    return None


def proc_cpu_ticks(pid):
    try:
        f = open("/proc/%d/stat" % pid).read().rsplit(")", 1)[1].split()
        return int(f[11]) + int(f[12])   # utime + stime (fields 14 and 15)
    except (OSError, IndexError, ValueError):
        return None


def scrapes(port):
    try:
        return json.loads(req(port, "GET", "/fake/scrapes", timeout=5)[2])["scrapes"]
    except Exception:
        return None


def sec_metrics(work):
    S = "metrics"
    G = LIB.GENERATION_METRIC

    # --- parse_since: digits only, nothing else of the query
    check(S, "parse_since: since=12 -> 12; other keys ignored", LIB.parse_since("x=1&since=12&y=2") == 12)
    check(S, "parse_since: missing, empty, negative, float, 19 digits, non-ASCII digits -> None",
          all(LIB.parse_since(q) is None for q in ("", "since=", "since=-1", "since=1.5", "since=1e3", "since=" + "9" * 19,
                                                  "since=\uff11\uff12", "since=12;rm", "sincex=1")))

    # --- DrmVram over a fake /proc
    proc = os.path.join(work, "fake-proc")
    make_fake_proc(proc, [
        (100, 3, "/dev/dri/renderD128", fdinfo("0000:03:00.0", 7, total_vram0="2048 KiB", resident_vram0="1024 KiB")),
        (100, 4, "/dev/dri/renderD128", fdinfo("0000:03:00.0", 7, total_vram0="2048 KiB", resident_vram0="1024 KiB")),  # same client
        (101, 5, "/dev/dri/renderD129", fdinfo("0000:83:00.0", 9, total_vram0="3 MiB")),   # no resident line: total
        (101, 6, "/dev/dri/renderD129", fdinfo("0000:83:00.0", 10, resident_vram0="1048576")),  # bytes, no unit
        (102, 7, "/home/x/not-a-gpu", fdinfo("0000:03:00.0", 11, resident_vram0="99 GiB")),   # not a DRM file
        (103, 8, "/dev/dri/card1", None),                                                   # fdinfo gone
    ])
    os.makedirs(os.path.join(proc, "self"), exist_ok=True)
    dv = LIB.DrmVram(proc)
    got = dv.read(0.0)
    check(S, "DrmVram: per card, one client counted once, resident before total, KiB / MiB / bytes",
          got == {"0000:03:00.0": 1024 * 1024, "0000:83:00.0": 3 * 1024 ** 2 + 1048576}, got)
    make_fake_proc(proc, [(104, 9, "/dev/dri/renderD128", fdinfo("0000:03:00.0", 12, resident_vram0="1 GiB"))])
    check(S, "DrmVram: a new DRM file is found at the next pass (rescan_s), not before",
          dv.read(10.0) == got and dv.read(31.0)["0000:03:00.0"] == 1024 * 1024 + 1024 ** 3, dv.read(31.0))
    check(S, "DrmVram: another account's processes are not read (uid filter) -> {}",
          LIB.DrmVram(proc, uid=os.getuid() + 1).read(0.0) == {})
    check(S, "DrmVram: no /proc -> None", LIB.DrmVram(os.path.join(work, "no-such-proc")).read(0.0) is None)

    # --- GpuLive over a fake xe sysfs (injected time)
    sysroot = os.path.join(work, "fake-sys-live")
    devs = make_live_sysfs(sysroot, [(0, "0000:03:00.0"), (1, "0000:83:00.0")])
    gl = LIB.GpuLive(sysroot, proc)
    info, live = gl.read(100.0, 6.0)
    check(S, "GpuLive: info per card (bdf, cap 275 W, max clock 2800 MHz, VRAM total null when the file is absent)",
          info == [{"card": 0, "bdf": "0000:03:00.0", "cap_w": 275.0, "max_freq_mhz": 2800, "vram_total_gib": None},
                   {"card": 1, "bdf": "0000:83:00.0", "cap_w": 275.0, "max_freq_mhz": 2800, "vram_total_gib": None}], info)
    check(S, "GpuLive: first read has clock, temp and VRAM but no power and no busy (no interval yet)",
          live[0] == {"card": 0, "power_w": None, "busy_pct": None, "freq_mhz": 2400, "temp_c": 61.0, "vram_used_gib": 1.0}
          and live[1]["vram_used_gib"] == 0.0, live)
    put(os.path.join(devs[0], "hwmon", "hwmon2", "energy1_input"), 1000000 + 400 * 2 * 1000000)   # 400 W over 2 s
    put(os.path.join(devs[0], "tile0", "gt0", "gtidle", "idle_residency_ms"), 5000 + 500)          # idle 0.5 of 2 s
    put(os.path.join(devs[0], "tile0", "gt0", "freq0", "act_freq"), 0)
    put(os.path.join(devs[0], "tile0", "physical_vram_size_bytes"), 32 * 1024 ** 3)
    info, live = gl.read(102.0, 6.0)
    check(S, "GpuLive: second read: 400 W, 75 % busy, clock 0, VRAM total when readable; card 1 (counters still) 0 W, 100 % busy",
          live[0]["power_w"] == 400.0 and live[0]["busy_pct"] == 75.0 and live[0]["freq_mhz"] == 0
          and info[0]["vram_total_gib"] == 32.0 and live[1]["power_w"] == 0.0 and live[1]["busy_pct"] == 100.0, live)
    put(os.path.join(devs[1], "tile0", "gt0", "gtidle", "idle_residency_ms"), 5000 + 2000)
    info, live = gl.read(104.0, 6.0)
    check(S, "GpuLive: a card idle the whole interval reads 0 % busy", live[1]["busy_pct"] == 0.0, live[1])
    info, live = gl.read(120.0, 6.0)
    check(S, "GpuLive: after a pause longer than the gap limit: no power, no busy (not averaged over the pause)",
          live[0]["power_w"] is None and live[0]["busy_pct"] is None, live[0])
    put(os.path.join(devs[0], "tile0", "gt0", "gtidle", "idle_residency_ms"), 10)   # counter went back
    info, live = gl.read(122.0, 6.0)
    check(S, "GpuLive: an idle counter that went back -> busy null", live[0]["busy_pct"] is None, live[0])
    check(S, "GpuLive: empty sysfs root -> ([], [])", LIB.GpuLive("", "").read(1.0) == ([], []))

    # --- MetricsHistory: rates, nulls, gaps, the fixed ring (injected time; no thread)
    feed = {"copies": [], "waiting": 0}
    hist = LIB.MetricsHistory(lambda: (feed["copies"], feed["waiting"]), sysfs_root="", proc_root="",
                              interval_s=2.0, window_s=600.0, idle_s=30.0)

    def m(gen, drafts=None, acc=None, steps=None, running=4.0, **kw):
        d = {G: gen, "vllm:num_requests_running": running, "vllm:num_requests_waiting": 1.0, "xenithium:request_slots": 16.0,
             "vllm:kv_cache_usage_perc": 0.25, "xenithium:kv_used_tokens": 262144.0, "xenithium:kv_pool_tokens": 1048576.0,
             "xenithium:kv_spill_saves_total": 3.0, "xenithium:kv_spill_restores_total": 1.0,
             "xenithium:kv_spill_index_moved_total": 0.0, "vllm:num_preemptions_total": 2.0}
        if drafts is not None:
            d[LIB.SPEC_DRAFTS_METRIC], d[LIB.SPEC_ACCEPTED_METRIC] = drafts, acc
        if steps is not None:
            d[LIB.STEPS_METRIC] = steps
        d.update(kw)
        return d

    feed["copies"] = [("copy1", True, m(1000.0, 100.0, 150.0, 500.0)), ("copy2", True, None)]
    s1 = hist.sample_once(now=0.0)
    check(S, "history: first sample: gap, no rates, gauges and counters as read, a down copy all null",
          s1["gap"] is True and s1["copies"][0]["tps"] is None and s1["copies"][0]["running"] == 4
          and s1["copies"][0]["kv_used_pct"] == 25.0 and s1["copies"][0]["spill_saves"] == 3 and s1["copies"][0]["preemptions"] == 2
          and s1["copies"][1]["metrics_ok"] is False and all(s1["copies"][1][k] is None for k in LIB.COPY_FIELDS), s1)
    feed["copies"] = [("copy1", True, m(1800.0, 300.0, 750.0, 720.0)), ("copy2", True, m(50.0))]
    s2 = hist.sample_once(now=2.0)
    c = s2["copies"][0]
    check(S, "history: rates over 2 s: 400 tok/s, 100 per request (4 running), 110 steps/s, 100 drafter steps/s",
          s2["gap"] is False and c["tps"] == 400.0 and c["per_request_tps"] == 100.0 and c["steps_ps"] == 110.0
          and c["spec_steps_ps"] == 100.0, c)
    check(S, "history: tokens per step = 1 + accepted / drafter steps = 1 + 600 / 200 = 4.0 (xenithium-bench's figure)",
          c["tok_per_step"] == 4.0, c)
    check(S, "history: a copy back from down has no rate on its first sample",
          s2["copies"][1]["metrics_ok"] is True and s2["copies"][1]["tps"] is None, s2["copies"][1])
    feed["copies"] = [("copy1", True, m(10.0, 300.0, 750.0, 900.0, running=0.0))]
    s3 = hist.sample_once(now=4.0)
    c = s3["copies"][0]
    check(S, "history: a counter that went back (restart) -> no rate; no drafter step -> tokens per step null; none running -> per request null",
          c["tps"] is None and c["tok_per_step"] is None and c["per_request_tps"] is None and c["steps_ps"] == 90.0, c)
    feed["copies"] = [("copy1", True, m(5000.0, 400.0, 900.0, 1000.0))]
    s4 = hist.sample_once(now=30.0)
    check(S, "history: a pause longer than 3 intervals -> gap, no rate across it", s4["gap"] is True and s4["copies"][0]["tps"] is None, s4)
    feed["copies"] = [("copy1", True, m(float("nan"), steps=float("inf"), **{"vllm:num_requests_running": float("nan")}))]
    s5 = hist.sample_once(now=32.0)
    try:
        json.dumps(s5, allow_nan=False)
        strict = True
    except ValueError:
        strict = False
    check(S, "history: NaN / Infinity readings become null (strict JSON)", strict and s5["copies"][0]["running"] is None, s5)
    check(S, "history: sample_once and snapshot start no thread", hist.threads_started == 0 and hist.thread is None)

    # the ring is fixed: capacity = window / interval, the oldest drop out; since= gives only newer samples
    big = LIB.MetricsHistory(lambda: (feed["copies"], 0), sysfs_root="", proc_root="", interval_s=2.0, window_s=600.0)
    feed["copies"] = [("copy%d" % i, True, m(1000.0 + i, 10.0, 20.0, 30.0)) for i in range(1, 5)]
    for i in range(1000):
        big.sample_once(now=2.0 * i)
    snap = big.snapshot()
    check(S, "ring: 1000 samples taken, 300 kept (10 min at 2 s), seq 1000, oldest 701",
          big.capacity == 300 and len(snap["samples"]) == 300 and snap["seq"] == 1000 and snap["samples"][0]["seq"] == 701, (big.capacity, len(snap["samples"])))
    check(S, "ring: since=990 -> the 10 newer samples; since=1000 -> none; since past the end -> none",
          [x["seq"] for x in big.snapshot(990)["samples"]] == list(range(991, 1001)) and big.snapshot(1000)["samples"] == []
          and big.snapshot(5000)["samples"] == [])
    check(S, "ring: payload keys", set(snap) == {"schema_version", "view", "lat_window_s", "instance", "interval_s", "window_s", "capacity",
                                                 "idle_stop_s", "seq", "sampling", "cards", "samples"} and snap["schema_version"] == 1, sorted(snap))
    # memory: a full ring of 4 copies and 16 cards, measured
    import tracemalloc
    cards16 = [{"card": i, "power_w": 200.5, "busy_pct": 97.5, "freq_mhz": 2800, "temp_c": 70.5, "vram_used_gib": 29.95} for i in range(16)]
    tracemalloc.start()
    before = tracemalloc.take_snapshot()
    full = LIB.MetricsHistory(lambda: (feed["copies"], 0), sysfs_root="", proc_root="", interval_s=2.0, window_s=600.0)
    full.gpu.read = lambda now, gap=None: ([], [dict(x) for x in cards16])
    for i in range(400):
        full.sample_once(now=2.0 * i)
    after = tracemalloc.take_snapshot()
    tracemalloc.stop()
    grown = sum(st.size_diff for st in after.compare_to(before, "filename"))
    full_json = len(json.dumps(full.snapshot()))
    print("MEASURE  ring memory: 300 samples x (4 copies + 16 cards) = %.2f MiB in Python, %.0f KiB as one full JSON answer"
          % (grown / 1048576.0, full_json / 1024.0))
    check(S, "ring: memory stays bounded (full ring of 4 copies + 16 cards under 8 MiB; it does not grow past capacity)",
          len(full.ring) == 300 and grown < 8 * 1048576, grown)

    # --- the lazy sampler thread: none until read, stops after idle_s
    calls = {"n": 0}

    def counted():
        calls["n"] += 1
        return [("copy1", True, m(1000.0 + calls["n"]))], 0

    lazy = LIB.MetricsHistory(counted, sysfs_root="", proc_root="", interval_s=0.2, idle_s=1.0)
    time.sleep(0.5)
    check(S, "sampler: nobody read -> no thread, no sample", lazy.thread is None and calls["n"] == 0)
    p = lazy.read()
    check(S, "sampler: the first read starts one thread and waits for its first sample",
          lazy.thread is not None and lazy.threads_started == 1 and len(p["samples"]) >= 1 and p["sampling"] is True, p)
    time.sleep(0.6)
    lazy.read()
    check(S, "sampler: reads while it runs start no second thread", lazy.threads_started == 1)
    stopped = poll(lambda: lazy.thread is None, timeout=4.0, every=0.1)
    n_stop = calls["n"]
    time.sleep(0.6)
    check(S, "sampler: idle_s after the last read the thread ends and sampling stops",
          stopped is True and calls["n"] == n_stop, (stopped, n_stop, calls["n"]))
    p = lazy.read()
    check(S, "sampler: a later read starts it again; its first sample after the pause is a gap",
          lazy.threads_started == 2 and p["samples"][-1]["gap"] is True, p["samples"][-1])
    lazy.stop()
    check(S, "sampler: stop() ends it", lazy.thread is None)

    # --- the route through the router: key, headers, read-only, payload, since, --no-ui, and what it costs
    froot = os.path.join(work, "fake-sys-route")
    make_live_sysfs(froot, [(0, "0000:03:00.0"), (1, "0000:83:00.0<b>")])   # a markup-looking name stays data
    pa, _ = fake("ma", extra=["--rich-metrics"])
    pb, _ = fake("mb", extra=["--rich-metrics"])
    err = os.path.join(work, "router-metrics.err")
    rp, rproc = start_router([pa, pb], extra=["--sysfs", froot, "--procfs", proc, "--health-interval", "300",
                                              "--metrics-interval", "0.5", "--metrics-idle", "2"], errpath=err)
    poll(lambda: scrapes(pa) and scrapes(pb), timeout=10)        # the health loop's first pass scraped both
    time.sleep(0.5)
    base_threads = proc_threads(rproc.pid)
    s0 = (scrapes(pa), scrapes(pb))
    st, h, body = req(rp, "GET", "/ui/api/metrics")
    e = json.loads(body)["error"] if st == 401 else None
    check(S, "route: no key -> 401 envelope + WWW-Authenticate",
          st == 401 and e == {"message": "invalid or missing API key", "type": "authentication_error", "code": 401}
          and h.get("www-authenticate") == "Bearer", (st, e, h))
    check(S, "route: wrong key -> 401", req(rp, "GET", "/ui/api/metrics", key="nope")[0] == 401)
    check(S, "route: key in the query string is not a key -> 401", req(rp, "GET", "/ui/api/metrics?key=" + KEY)[0] == 401)
    time.sleep(1.2)
    check(S, "route: a refused read samples nothing (no scrape, no thread)",
          (scrapes(pa), scrapes(pb)) == s0 and proc_threads(rproc.pid) == base_threads, ((scrapes(pa), scrapes(pb)), s0, proc_threads(rproc.pid), base_threads))
    for meth in ("POST", "PUT", "DELETE"):
        st, _, _ = req(rp, meth, "/ui/api/metrics", key=KEY, body=b"{}", headers={"Content-Type": "application/json"})
        check(S, "route: %s (key) -> not served (read-only)" % meth, st in (404, 501), st)
    st, h, body = req(rp, "HEAD", "/ui/api/metrics", key=KEY)
    check(S, "route: HEAD (key) -> 200, no body, the UI security headers",
          st == 200 and body == b"" and h.get("content-security-policy") == LIB.CSP, (st, h))
    st, h, body = req(rp, "GET", "/ui/api/metrics", key=KEY)
    p = json.loads(body) if st == 200 else {}
    check(S, "route: GET (key) -> 200 JSON with Cache-Control no-store, nosniff and the unchanged CSP",
          st == 200 and h.get("content-type") == "application/json" and h.get("cache-control") == "no-store"
          and h.get("x-content-type-options") == "nosniff" and h.get("content-security-policy") == LIB.CSP, (st, h))
    check(S, "route: payload: schema 1, 2 s -> 0.5 s interval as set, the two copies, the two cards",
          p.get("schema_version") == 1 and p.get("interval_s") == 0.5 and p["samples"]
          and [c["name"] for c in p["samples"][-1]["copies"]] == ["copy1", "copy2"] and [c["card"] for c in p["cards"]] == [0, 1], p)
    check(S, "route: a markup-looking card address is passed as JSON data, unchanged",
          p.get("cards") and p["cards"][1]["bdf"] == "0000:83:00.0<b>", p.get("cards"))
    flat = body.decode("utf-8", "replace")
    check(S, "route: never the key, nor the key file's path", KEY not in flat and KEYFILE not in flat)

    def settled():
        st, _, b = req(rp, "GET", "/ui/api/metrics", key=KEY)
        d = json.loads(b) if st == 200 else None
        if not d or len(d["samples"]) < 3:
            return None
        c = d["samples"][-1]["copies"][0]
        return d if c["tps"] is not None and c["tok_per_step"] is not None else None

    p = poll(settled, timeout=10)
    c = p["samples"][-1]["copies"][0] if p else {}
    check(S, "route: rates from the fake's /metrics: ~300 tok/s, 3.0 tokens per step, ~110 steps/s, counters as integers",
          p is not None and 250 < c["tps"] < 350 and c["tok_per_step"] == 3.0 and 90 < c["steps_ps"] < 130
          and isinstance(c["spill_saves"], int) and isinstance(c["preemptions"], int) and 9 < c["kv_used_pct"] < 16, c)
    cards = p["samples"][-1]["cards"] if p else []
    check(S, "route: card readings from sysfs: 0 W and 100 % busy (counters standing still), clock 2400, VRAM 1 GiB on card 0",
          len(cards) == 2 and cards[0]["power_w"] == 0.0 and cards[0]["busy_pct"] == 100.0 and cards[0]["freq_mhz"] == 2400
          and cards[0]["vram_used_gib"] is not None, cards)
    seq = p["seq"] if p else 0
    time.sleep(1.2)
    st, _, b = req(rp, "GET", "/ui/api/metrics?since=%d" % seq, key=KEY)
    d = json.loads(b)
    check(S, "route: ?since=<seq> -> only the newer samples", st == 200 and d["samples"] and all(x["seq"] > seq for x in d["samples"])
          and len(d["samples"]) <= 6, [x["seq"] for x in d["samples"]])
    for q in ("?since=abc", "?since=-1", "?since=" + "9" * 30, "?since=1&since=2", "?x=<script>"):
        st, _, b = req(rp, "GET", "/ui/api/metrics" + q, key=KEY)
        check(S, "route: odd query %r -> 200, read as no since or the first since" % q, st == 200 and "samples" in json.loads(b), st)
    logs = open(err).read()
    check(S, "route: the log lines carry the path only (no query, no key)", "since=" not in logs and KEY not in logs
          and "GET /ui/api/metrics 200" in logs, logs[-300:])

    # what it costs: watched (a read every 0.5 s) vs nobody watching, measured on the router process
    t0c, w0 = proc_cpu_ticks(rproc.pid), (scrapes(pa), scrapes(pb))
    t_start = time.time()
    while time.time() - t_start < 4.0:
        req(rp, "GET", "/ui/api/metrics?since=%d" % seq, key=KEY)
        time.sleep(0.5)
    t1c, w1 = proc_cpu_ticks(rproc.pid), (scrapes(pa), scrapes(pb))
    poll(lambda: proc_threads(rproc.pid) == base_threads + 1, timeout=1.0, every=0.05)   # the last request's thread ends
    watched_threads = proc_threads(rproc.pid)
    back = poll(lambda: proc_threads(rproc.pid) == base_threads, timeout=8, every=0.2)
    time.sleep(0.6)
    t2c, i0 = proc_cpu_ticks(rproc.pid), (scrapes(pa), scrapes(pb))
    time.sleep(4.0)
    t3c, i1 = proc_cpu_ticks(rproc.pid), (scrapes(pa), scrapes(pb))
    hz = os.sysconf("SC_CLK_TCK")
    n_watch = (w1[0] - w0[0])
    print("MEASURE  watched 4 s (reads every 0.5 s, samples every 0.5 s, 2 copies + 2 cards): %d + %d scrapes, router CPU %.3f s"
          " (%.1f ms per sample); threads %s vs %s idle"
          % (w1[0] - w0[0], w1[1] - w0[1], (t1c - t0c) / hz, 1000.0 * (t1c - t0c) / hz / max(1, n_watch), watched_threads, base_threads))
    print("MEASURE  nobody watching 4 s: %d + %d scrapes, router CPU %.3f s, threads %s"
          % (i1[0] - i0[0], i1[1] - i0[1], (t3c - t2c) / hz, proc_threads(rproc.pid)))
    check(S, "cost: while watched, one sampler thread and ~one scrape per copy per interval",
          watched_threads == base_threads + 1 and 5 <= n_watch <= 12, (watched_threads, base_threads, n_watch))
    check(S, "cost: idle_s after the last read the sampler thread is gone", back is True, proc_threads(rproc.pid))
    check(S, "cost: nobody watching -> no scrape at all and (near) zero router CPU",
          i1 == i0 and (t3c - t2c) <= max(2, hz // 50), (i0, i1, t3c - t2c))

    # --no-ui and the single-copy UI
    rn, _ = start_router([pa], extra=["--sysfs", "", "--no-ui"])
    check(S, "--no-ui: /ui/api/metrics -> 404", req(rn, "GET", "/ui/api/metrics", key=KEY)[0] == 404)
    pu, _ = start_ui("http://127.0.0.1:%d" % pa, extra=["--sysfs", "", "--key-file", KEYFILE, "--metrics-interval", "0.5"])
    check(S, "single: no key -> 401", req(pu, "GET", "/ui/api/metrics")[0] == 401)
    st, h, b = req(pu, "GET", "/ui/api/metrics", key=KEY)
    d = json.loads(b) if st == 200 else {}
    check(S, "single: GET (key) -> 200, one copy named copy1, no cards with --sysfs '', the security headers",
          st == 200 and d["samples"] and [c["name"] for c in d["samples"][-1]["copies"]] == ["copy1"] and d["cards"] == []
          and h.get("content-security-policy") == LIB.CSP, (st, d))
    pu2, _ = start_ui("http://127.0.0.1:%d" % pa, extra=["--sysfs", "", "--no-ui"])
    check(S, "single --no-ui: /ui/api/metrics -> 404", req(pu2, "GET", "/ui/api/metrics")[0] == 404)

    # --- the page: the Metrics tab's code under the auditor's rules
    html = open(INDEX, encoding="utf-8").read()
    app_js = open(APP_JS, encoding="utf-8").read()
    chat_js = open(CHAT_JS, encoding="utf-8").read()
    all_js = app_js + "\n" + chat_js
    check(S, "page: a Metrics tab button and panel, wired into TAB_IDS",
          'id="tab-metrics"' in html and 'id="panel-metrics"' in html and '"metrics"' in re.search(r"var TAB_IDS = \[[^\]]*\]", app_js).group(0))
    check(S, "page: END_METRICS is root-relative and the only query it adds is view=hour (a constant) and ?since=<a number it computed>",
          'var END_METRICS = "/ui/api/metrics";' in app_js and app_js.count("fetch(END_METRICS") == 1
          and 'query.push("view=hour")' in app_js and 'query.push("since=" + String(mx.seq))' in app_js
          and 'fetch(END_METRICS + (query.length ? "?" + query.join("&") : ""),' in app_js
          and "mx.seq = Math.floor(s.seq)" in app_js)
    code = re.sub(r"<!--.*?-->", " ", re.sub(r"/\*.*?\*/", " ", html + "\n" + all_js, flags=re.S), flags=re.S)   # outside comments
    check(S, "page: no HTML sink in the code (innerHTML, outerHTML, insertAdjacentHTML, DOMParser, srcdoc, createContextualFragment)",
          not re.search(r"\b(innerHTML|outerHTML|insertAdjacentHTML|DOMParser|srcdoc|createContextualFragment)\b", code))
    check(S, "page: no inline event handler attributes set from script", not re.search(r"setAttribute\(\s*[\"']on", all_js)
          and not re.search(r"\.on[a-z]+\s*=(?!=)", all_js))
    check(S, "page: SVG elements only through createElementNS(SVG_NS, ...), attributes from code, text via textContent",
          all_js.count("createElementNS(") == 1 and "document.createElementNS(SVG_NS, tag)" in app_js)
    mxjs = app_js[app_js.index("/* ------------------------------------- Metrics tab"):app_js.index("/* ---------------------------------- tabs & wiring")]
    literals = re.findall(r'"((?:[^"\\\n]|\\.)*)"', mxjs)
    check(S, "page: the Metrics code builds no markup: no string literal with a tag, text set with textContent / el()",
          not [x for x in literals if re.search(r"<[A-Za-z/!]", x)] and "textContent" in mxjs and "nodeValue" not in mxjs,
          [x for x in literals if re.search(r"<[A-Za-z/!]", x)][:3])
    check(S, "page: polling only while the panel is shown and the browser tab visible (document.hidden, selectTab, visibilitychange)",
          "return state.authed && !document.hidden && !!p && !p.hasAttribute(\"hidden\");" in app_js
          and 'if (name === "metrics") { mxStart(); } else { mxStop(); }' in app_js
          and "if (document.hidden) { stopPolling(); mxStop(); }" in app_js)
    check(S, "page: Lock forgets the charts (resetMetrics in lockDown)", re.search(r"function lockDown\(\) \{[^}]*resetMetrics\(\);", app_js) is not None)
    dark = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"]
    light = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
    slots_ok = all(("--mx-s%d: %s;" % (i + 1, dark[i])) in html for i in range(8)) and \
        all(html.count("--mx-s%d: %s;" % (i + 1, light[i])) == 2 for i in range(8))
    check(S, "page: the 8 validated series colours per theme in their fixed order (dark default, OS-light and toggle-light)", slots_ok)
    check(S, "page: series colours are used only for lines, dots and swatches, never for text",
          not re.search(r"\.mx-(tick|endval|note|reflabel|sub|legend|when)[^{]*\{[^}]*var\(--mx-s", html)
          and not re.search(r"(?<![-\w])color:\s*var\(--mx-s", html))
    check(S, "page: one y-axis per chart (a single Y scale function in the drawing code)", mxjs.count("function Y(") == 1)
    sec_c636(work)          # c636: D3-suspended skip, static sysfs cache, 6 s DRM fdinfo cache (tests (a)-(e))


# ------------------------------------------------- section: metrics (c636 CPU cuts)
KEYS7 = ("card", "bdf", "temp_pkg_c", "temp_vram_c", "power_w", "cap_w", "fan_rpm")   # read_gpu_hwmon's card dict


def c636_tree(root, cards, labels=20, suspended=()):
    """A fake xe sysfs shaped like octo's 12-card box, for the c636 CPU tests. cards = [(n, bdf)]; returns {n: dev}.

    Per card: 20 temp*_label files (temp1 "pkg", temp2 "vram", the rest "other" -- the labels never change, so they
    are what a static-layout cache is allowed to remember), energy1 "card", power1_cap, fan1_input, the gt0 clock and
    idle files, and power/runtime_status ("suspended" for the cards named in `suspended`)."""
    devs = {}
    for n, bdf in cards:
        dev = os.path.join(root, "pci", bdf)
        hw = os.path.join(dev, "hwmon", "hwmon0")
        for d in (hw, os.path.join(dev, "tile0", "gt0", "freq0"), os.path.join(dev, "tile0", "gt0", "gtidle"),
                  os.path.join(dev, "power"), os.path.join(root, "class", "drm", "card%d" % n)):
            os.makedirs(d, exist_ok=True)
        os.symlink(dev, os.path.join(root, "class", "drm", "card%d" % n, "device"))
        put(os.path.join(hw, "name"), "xe")
        put(os.path.join(hw, "power1_cap"), 275000000)
        put(os.path.join(hw, "fan1_input"), 1234)
        put(os.path.join(hw, "energy1_label"), "card")
        put(os.path.join(hw, "energy1_input"), 1000000)
        for i in range(1, labels + 1):
            put(os.path.join(hw, "temp%d_label" % i), "pkg" if i == 1 else ("vram" if i == 2 else "other"))
            put(os.path.join(hw, "temp%d_input" % i), 60000 + i)
        put(os.path.join(dev, "tile0", "gt0", "freq0", "act_freq"), 2400)
        put(os.path.join(dev, "tile0", "gt0", "freq0", "rp0_freq"), 2800)
        put(os.path.join(dev, "tile0", "gt0", "gtidle", "idle_residency_ms"), 5000)
        put(os.path.join(dev, "power", "runtime_status"), "suspended" if n in suspended else "active")
        devs[n] = dev
    return devs


def open_spy(fn, *a, **kw):
    """(fn(*a, **kw), [paths passed to builtins.open while it ran]). The lib calls the builtin open() everywhere, so
    patching it here counts every sysfs / fdinfo file the reader touches."""
    real = builtins.open
    seen = []

    def spy(file, *args, **kwargs):
        seen.append(file if isinstance(file, str) else getattr(file, "name", repr(file)))
        return real(file, *args, **kwargs)

    builtins.open = spy
    try:
        return fn(*a, **kw), list(seen)
    finally:
        builtins.open = real


def sec_c636(work):
    """c636: the Metrics tab's CPU cuts -- skip D3-suspended cards, cache the static sysfs hwmon layout, refresh the
    DRM fdinfo at most every read_s. Written against TASK.md's contract; every value here is injected, no sleeps."""
    S = "metrics"
    HW = "hwmon/hwmon0"

    # (a) the static plan is remembered, the readings are not: over 5 polls with a rising energy counter the cached
    #     read_gpu_hwmon() returns exactly the dicts a freshly re-discovered reader returns.
    root_a = os.path.join(work, "c636-a")
    root_a2 = os.path.join(work, "c636-a-fresh")     # a copy, re-discovered every call (now jumps 61 s)
    devs_a = c636_tree(root_a, [(0, "0000:03:00.0"), (1, "0000:83:00.0")])
    devs_a2 = c636_tree(root_a2, [(0, "0000:03:00.0"), (1, "0000:83:00.0")])
    tr_a, tr_a2 = LIB.MetricsTracker(), LIB.MetricsTracker()
    keysets, mismatches = [], []
    for i in range(5):
        for dev in devs_a.values():
            put(os.path.join(dev, HW, "energy1_input"), 1000000 + 400_000_000 * (i + 1))
            put(os.path.join(dev, HW, "temp1_input"), 60000 + 1000 * i)
            put(os.path.join(dev, HW, "temp2_input"), 60002 + 1000 * i)
            put(os.path.join(dev, HW, "fan1_input"), 1000 + i)
        got = LIB.read_gpu_hwmon(root_a, tracker=tr_a, now=float(i))
        keysets.append([tuple(sorted(g)) for g in got])
        for dev in devs_a2.values():                 # 400 W over 61 s per step: the same 400.0 W, a rebuilt plan
            put(os.path.join(dev, HW, "energy1_input"), 1000000 + 400_000_000 * 61 * (i + 1))
            put(os.path.join(dev, HW, "temp1_input"), 60000 + 1000 * i)
            put(os.path.join(dev, HW, "temp2_input"), 60002 + 1000 * i)
            put(os.path.join(dev, HW, "fan1_input"), 1000 + i)
        fresh = LIB.read_gpu_hwmon(root_a2, tracker=tr_a2, now=61.0 * (i + 1))
        if got != fresh:
            mismatches.append((i, got, fresh))
    check(S, "c636-a: 5 cached polls keep the same 7-key card dicts (no key added, none dropped) while energy rises",
          len(keysets) == 5 and all(k == keysets[0] for k in keysets)
          and keysets[0] == [tuple(sorted(KEYS7))] * 2, keysets[0])
    check(S, "c636-a: the cached reads equal the freshly re-discovered ones on all 5 polls (temps, fan, power unfrozen)",
          not mismatches, mismatches[:1])
    for dev in devs_a.values():
        put(os.path.join(dev, HW, "energy1_input"), 1000000 + 400_000_000 * 6)
    last_a = LIB.read_gpu_hwmon(root_a, tracker=tr_a, now=5.0)
    check(S, "c636-a: on a cached poll the dynamic values are the current ones (400 W, 64.0 C, 64.002 C, fan 1004)",
          all(g["power_w"] == 400.0 and g["temp_pkg_c"] == 64.0 and g["temp_vram_c"] == 64.002
              and g["fan_rpm"] == 1004 and g["cap_w"] == 275.0 for g in last_a), last_a)

    # (b) a changed dynamic file shows up on the very next read; a changed label, a new card and a removed card show
    #     up at the 60 s rebuild with an injected now.
    root_b = os.path.join(work, "c636-b")
    devs_b = c636_tree(root_b, [(0, "0000:03:00.0"), (1, "0000:83:00.0")])
    tr_b = LIB.MetricsTracker()
    first_b = LIB.read_gpu_hwmon(root_b, tracker=tr_b, now=0.0)
    check(S, "c636-b: baseline -- two xe cards, pkg 60.001 C, vram 60.002 C",
          [g["card"] for g in first_b] == [0, 1] and first_b[0]["temp_pkg_c"] == 60.001
          and first_b[0]["temp_vram_c"] == 60.002, first_b)
    put(os.path.join(devs_b[0], HW, "temp1_input"), 77000)
    put(os.path.join(devs_b[0], HW, "energy1_input"), 900_000_000)
    next_b = LIB.read_gpu_hwmon(root_b, tracker=tr_b, now=1.0)
    check(S, "c636-b: a changed dynamic file (temp1_input, energy1_input) is read on the next poll, not cached",
          next_b[0]["temp_pkg_c"] == 77.0 and next_b[0]["power_w"] == 899.0, next_b[0])
    put(os.path.join(devs_b[0], HW, "temp1_label"), "vram")    # the pkg label goes away, a vram label appears
    put(os.path.join(devs_b[0], HW, "temp2_label"), "other")   # and the old vram label stops being one
    c636_tree(root_b, [(2, "0000:af:00.0")])                   # a card appears
    cdir = os.path.join(root_b, "class", "drm", "card1")
    os.unlink(os.path.join(cdir, "device"))
    os.rmdir(cdir)                                             # and a card is removed
    rebuilt = LIB.read_gpu_hwmon(root_b, tracker=tr_b, now=63.0)
    check(S, "c636-b: the 60 s rebuild picks up the changed temp labels, the new card and the removed card",
          [g["card"] for g in rebuilt] == [0, 2]
          and rebuilt[0]["temp_pkg_c"] is None and rebuilt[0]["temp_vram_c"] == 77.0
          and rebuilt[1]["temp_pkg_c"] == 60.001, rebuilt)

    # (c) the layout is discovered once: 12 cards x 20 temp*_label files, the 2nd call opens at most 12*6 files.
    root_c = os.path.join(work, "c636-c")
    c636_tree(root_c, [(n, "0000:%02x:00.0" % (3 + 40 * n)) for n in range(12)])
    _, opens1 = open_spy(LIB.read_gpu_hwmon, root_c)
    _, opens2 = open_spy(LIB.read_gpu_hwmon, root_c)
    check(S, "c636-c: 12 cards x 20 temp labels -- the 2nd call opens <= 12*6 files, far below the 1st's",
          len(opens2) <= 12 * 6 and len(opens2) < len(opens1), {"first": len(opens1), "second": len(opens2)})
    check(S, "c636-c: the 2nd call still opens one runtime_status per card plus its dynamic readings",
          len(opens2) >= 12, len(opens2))

    # (d) a D3-suspended card is never woken: nothing under its hwmon/ or tile0/ is opened, and it reports 0 % busy,
    #     0 MHz, no power and no temperature; when it wakes, its first poll has no power and no busy.
    root_d = os.path.join(work, "c636-d")
    devs_d = c636_tree(root_d, [(0, "0000:03:00.0"), (1, "0000:83:00.0")], suspended=(1,))
    gl = LIB.GpuLive(root_d, "")

    def under(p, n, rel, dev):
        """True when this opened path is <card n>/device/<rel>/... (the lib may open it through the class/drm symlink
        or through the pci target -- both are the same card)."""
        bases = (os.path.join(root_d, "class", "drm", "card%d" % n, "device"), dev)
        return any(p.startswith(os.path.join(b, rel, "")) for b in bases)

    # the poll that builds the static plan: the suspended card's labels may be read once (they are RAM strings and do
    # not wake D3), but none of its D3-waking registers may be, and nothing of its tile0/.
    (info, live), opens = open_spy(gl.read, 100.0, 6.0)
    registers = [p for p in opens if under(p, 1, "hwmon", devs_d[1])
                 and (p.endswith("power1_cap") or p.endswith("fan1_input")
                      or re.search(r"/temp\d+_input$", p) or re.search(r"/energy\d+_input$", p))]
    check(S, "c636-d: the suspended card's D3-waking registers (power1_cap, fan1_input, temp*_input, energy*_input) "
          "are not opened, not even on the poll that builds the plan", not registers, registers[:6])
    tile1 = [p for p in opens if under(p, 1, "tile0", devs_d[1])]
    check(S, "c636-d: nothing under the suspended card's tile0/ is opened (no gtidle, no act_freq)", not tile1, tile1)
    check(S, "c636-d: the active card is still read from its own hwmon/ and tile0/ (the spy is not blind)",
          any(under(p, 0, "hwmon", devs_d[0]) for p in opens)
          and any(under(p, 0, "tile0", devs_d[0]) for p in opens), opens[:6])
    check(S, "c636-d: suspended card -> busy_pct 0.0, freq_mhz 0, power_w None, temp_c None; both cards still listed",
          [g["card"] for g in info] == [0, 1] and live[1]["busy_pct"] == 0.0 and live[1]["freq_mhz"] == 0
          and live[1]["power_w"] is None and live[1]["temp_c"] is None, (info, live))
    check(S, "c636-d: the active card keeps its real readings on the same poll (2400 MHz, 60.0 C, no power or busy yet)",
          live[0]["freq_mhz"] == 2400 and live[0]["temp_c"] == 60.0 and live[0]["power_w"] is None
          and live[0]["busy_pct"] is None, live[0])
    # steady state: the plan is cached, so a suspended card must open nothing at all under its hwmon/ or tile0/.
    (info, live), opens2 = open_spy(gl.read, 101.0, 6.0)
    steady = [p for p in opens2 if under(p, 1, "hwmon", devs_d[1]) or under(p, 1, "tile0", devs_d[1])]
    check(S, "c636-d: on a steady-state poll (plan cached) the suspended card opens NOTHING under its hwmon/ or tile0/",
          not steady, steady[:6])
    put(os.path.join(devs_d[1], "power", "runtime_status"), "active")
    put(os.path.join(devs_d[1], HW, "energy1_input"), 1000000 + 300_000_000)
    put(os.path.join(devs_d[1], "tile0", "gt0", "gtidle", "idle_residency_ms"), 5000 + 500)
    info, live = gl.read(102.0, 6.0)
    check(S, "c636-d: the first poll after the wake has no power and no busy (the sleep is not averaged in)",
          live[1]["power_w"] is None and live[1]["busy_pct"] is None
          and live[1]["temp_c"] == 60.0 and live[1]["freq_mhz"] == 2400, live[1])
    put(os.path.join(devs_d[1], HW, "energy1_input"), 1000000 + 900_000_000)   # 600 J over 2 s = 300 W
    put(os.path.join(devs_d[1], "tile0", "gt0", "gtidle", "idle_residency_ms"), 5000 + 1000)
    info, live = gl.read(104.0, 6.0)
    check(S, "c636-d: the second poll after the wake has real power (300 W) and busy (75 %)",
          live[1]["power_w"] == 300.0 and live[1]["busy_pct"] == 75.0, live[1])

    # (e) the DRM fdinfo is read at most every read_s (6 s): two reads 2 s apart open it once, a read 7 s later
    #     reopens it and picks up the change, and the 30 s /proc rescan is untouched by read_s.
    proc_e = os.path.join(work, "c636-proc")
    make_fake_proc(proc_e, [
        (200, 3, "/dev/dri/renderD128", fdinfo("0000:03:00.0", 7, total_vram0="2048 KiB", resident_vram0="1024 KiB")),
        (201, 4, "/dev/dri/renderD129", fdinfo("0000:83:00.0", 8, resident_vram0="2048 KiB")),
    ])
    os.makedirs(os.path.join(proc_e, "self"), exist_ok=True)
    dv = LIB.DrmVram(proc_e)
    got, opens1 = open_spy(dv.read, 0.0)
    fd1 = [p for p in opens1 if "/fdinfo/" in p]
    got2, opens2 = open_spy(dv.read, 2.0)
    fd2 = [p for p in opens2 if "/fdinfo/" in p]
    check(S, "c636-e: two reads 2 s apart open the fdinfo files once (0 opens on the 2nd) and answer the same",
          len(fd1) == 2 and len(fd2) == 0 and got2 == got, {"first": len(fd1), "second": len(fd2), "got": got})
    put(os.path.join(proc_e, "200", "fdinfo", "3"),
        fdinfo("0000:03:00.0", 7, total_vram0="2048 KiB", resident_vram0="2048 KiB"))
    got3, opens3 = open_spy(dv.read, 7.0)
    fd3 = [p for p in opens3 if "/fdinfo/" in p]
    check(S, "c636-e: a read 7 s later (past read_s) reopens the fdinfo files and picks up the changed residency",
          len(fd3) == 2 and got3 == {"0000:03:00.0": 2 * 1024 ** 2, "0000:83:00.0": 2 * 1024 ** 2},
          {"opens": len(fd3), "got3": got3})
    got4, _ = open_spy(dv.read, 8.0)
    check(S, "c636-e: 1 s after that read it is cached again (still inside read_s)", got4 == got3, got4)
    dv2 = LIB.DrmVram(proc_e)
    base = dv2.read(0.0)
    make_fake_proc(proc_e, [(202, 5, "/dev/dri/renderD130", fdinfo("0000:af:00.0", 13, resident_vram0="1 GiB"))])
    check(S, "c636-e: read_s does not shorten the rescan -- unchanged at 10 s, the new card at 31 s (the rc11 tests)",
          dv2.read(10.0) == base and dv2.read(31.0).get("0000:af:00.0") == 1024 ** 3, dv2.read(31.0))


C643_TOKENS_HYPHEN = ["bline-0123456789abcdef0123456789abcdef", "sk-proj-abcdef1234567890",
                      "sk-ant-api03-abcdef1234567890"]
C643_TOKENS_ALL = C643_TOKENS_HYPHEN + ["bline_abcdef1234567890", "sk_abcdef1234567890",
                                        "ghp_abcdef1234567890", "hf_abcdef1234567890"]


def c643_paths_under(opens, root, devs, n, rel, waking_only=False):
    """Opened paths that live under card n's <rel>/ (the lib may reach the card through the class/drm
    symlink or through the pci target -- both are the same card). waking_only keeps just the D3-waking
    registers (power1_cap, fan1_input, temp*_input, energy*_input)."""
    bases = (os.path.join(root, "class", "drm", "card%d" % n, "device"), devs[n])
    out = []
    for p in opens:
        if not any(str(p).startswith(os.path.join(b, rel, "")) for b in bases):
            continue
        if not waking_only:
            out.append(p)
        elif (str(p).endswith("power1_cap") or str(p).endswith("fan1_input")
              or re.search(r"/temp\d+_input$", str(p)) or re.search(r"/energy\d+_input$", str(p))):
            out.append(p)
    return out


def sec_c643(work):
    """c643-t5-ui-chat: F4 (GET /ui/api/status must not wake a PCIe D3 card), F11a (hyphenated bline-/sk-
    export redaction), F12b (chat_id on the agent turn), F13b (skills_used persisted and re-rendered),
    F20 (dynamic composer capability badge). Python half here; the JS half runs in node below."""
    S = "c643"
    HW = "hwmon/hwmon0"

    # ---------------- F4 (Python): build_status_payload must not wake a D3-suspended card ----------
    root = os.path.join(work, "c643-f4")
    devs = c636_tree(root, [(0, "0000:03:00.0"), (1, "0000:83:00.0")], suspended=(1,))
    tr = LIB.MetricsTracker()

    # poll 1 builds the static layout, poll 2 feeds the power tracker, poll 3 is the steady-state 2 s
    # poll that the Status tab actually repeats -- and the one that is spied.
    LIB.build_status_payload("single", "http://x/v1", None, [], 0, tracker=tr, sysfs_root=root)
    put(os.path.join(devs[0], HW, "energy1_input"), 1000000 + 400_000_000)
    p2 = LIB.build_status_payload("single", "http://x/v1", None, [], 0, tracker=tr, sysfs_root=root)
    g2 = {g["card"]: g for g in p2["gpus"]}
    check(S, "F4: the active card's power_w becomes a live number once the tracker has two samples "
          "(the tracker path is not skipped for active cards)",
          isinstance(g2[0]["power_w"], (int, float)) and g2[0]["power_w"] is not None, g2[0])

    payload, opens = open_spy(LIB.build_status_payload, "single", "http://x/v1", None, [], 0,
                              tracker=tr, sysfs_root=root)
    g = {x["card"]: x for x in payload["gpus"]}
    suspended_hw = c643_paths_under(opens, root, devs, 1, "hwmon")
    check(S, "F4: on the steady-state /ui/api/status poll ZERO files under the suspended card's hwmon/ are opened",
          not suspended_hw, suspended_hw[:6])
    check(S, "F4: the suspended card still reports the same 7 keys with temp_pkg_c / power_w / fan_rpm None",
          sorted(g[1]) == sorted(KEYS7) and g[1]["temp_pkg_c"] is None and g[1]["power_w"] is None
          and g[1]["fan_rpm"] is None and g[1]["cap_w"] is None, g[1])
    check(S, "F4: cap_w is None too -- the power1_cap register of a card asleep since boot is never read "
          "(c636 keeps the last known cap only once one has been seen)", g[1]["cap_w"] is None, g[1])
    check(S, "F4: the active card keeps its real readings on that same poll (60.001 C, 60.002 C, 275 W, fan 1234)",
          g[0]["temp_pkg_c"] == 60.001 and g[0]["temp_vram_c"] == 60.002
          and g[0]["cap_w"] == 275.0 and g[0]["fan_rpm"] == 1234, g[0])
    check(S, "F4: the spy is not blind -- the active card's hwmon/ files ARE opened on that same poll",
          bool(c643_paths_under(opens, root, devs, 0, "hwmon")), c643_paths_under(opens, root, devs, 0, "hwmon")[:6])

    root_cold = os.path.join(work, "c643-f4-cold")
    devs_c = c636_tree(root_cold, [(0, "0000:03:00.0"), (1, "0000:83:00.0")], suspended=(1,))
    _, opens_c = open_spy(LIB.build_status_payload, "single", "http://x/v1", None, [], 0,
                          tracker=LIB.MetricsTracker(), sysfs_root=root_cold)
    cold_wake = c643_paths_under(opens_c, root_cold, devs_c, 1, "hwmon", waking_only=True)
    check(S, "F4: not even the plan-building poll opens a D3-waking register (power1_cap, fan1_input, "
          "temp*_input, energy*_input) of the suspended card", not cold_wake, cold_wake[:6])
    check(S, "F4: build_status_payload source really passes skip_suspended=True to read_gpu_hwmon",
          "read_gpu_hwmon(sysfs_root, tracker=tracker, skip_suspended=True)" in open(
              os.path.join(SCRIPTS, "bline_ui_lib.py"), encoding="utf-8").read())

    # ---------------- F11a (Python): hyphenated bline- / sk- tokens are scrubbed -------------------
    leaked = [t for t in C643_TOKENS_ALL if t in CHAT_STORE.redact_text("key = " + t + " end", strip_paths=True)]
    check(S, "F11a: bline_chat_store.redact_text(strip_paths=True) scrubs hyphenated AND underscored "
          "bline-/sk-/ghp_/gho_/hf_ tokens", not leaked, leaked)
    doc = {"messages": [{"role": "assistant", "content": " ".join(C643_TOKENS_ALL), "created_at": 1.0}]}
    exp = CHAT_STORE.sanitize_chat_for_export(doc, api_key=KEY)
    leaked_exp = [t for t in C643_TOKENS_ALL if t in exp["messages"][0]["content"]]
    check(S, "F11a: sanitize_chat_for_export() scrubs every one of those tokens out of the exported content",
          not leaked_exp and "(redacted)" in exp["messages"][0]["content"], leaked_exp)
    untouched = "the token bline and the word sk- alone are not secrets"
    check(S, "F11a: bare prefixes with no separator are left alone (no over-redaction)",
          CHAT_STORE.redact_text(untouched, strip_paths=True) == untouched,
          CHAT_STORE.redact_text(untouched, strip_paths=True))

    # ---------------- F13b (Python): the store already round-trips skills_used ---------------------
    store = CHAT_STORE.ChatStore(os.path.join(work, "c643-home"), api_key=KEY)
    made = store.create_chat({"id": "c643-1", "title": "skills", "messages": [
        {"role": "user", "content": "run the demo skill", "created_at": 1.0},
        {"role": "assistant", "content": "done", "created_at": 2.0, "skills_used": ["demo-skill", "other"]}
    ]})
    back = store.get_chat("c643-1")
    check(S, "F13b: bline_chat_store round-trips skills_used on an assistant message (slugs preserved, in order)",
          back["messages"][1].get("skills_used") == ["demo-skill", "other"], back["messages"][1])
    user_back = store.get_chat("c643-1")["messages"][0]
    check(S, "F13b: skills_used is an assistant-only field (a user message never grows one)",
          "skills_used" not in user_back, user_back)

    # ---------------- the JS half ------------------------------------------------------------------
    import shutil
    if shutil.which("node") is None:
        print("SKIP  c643  JS checks in node (node is not installed here)")
        return
    for asset in (APP_JS, CHAT_JS, AGENT_JS):
        r = subprocess.run(["node", "--check", asset], capture_output=True, text=True, timeout=10)
        check(S, "node --check %s" % os.path.basename(asset), r.returncode == 0, r.stderr[-200:])

    # (1) app.js: the 2 s /ui/api/status poll only runs while the Status tab is the active tab.
    poll_harness = r"""
const fs = require("fs");
const realSetTimeout = setTimeout;
const appCode = fs.readFileSync(process.argv[2], "utf8");

class N {
  constructor(tag) {
    this.tagName = String(tag || "").toUpperCase();
    this.children = []; this.attrs = {}; this.listeners = {}; this.style = {};
    this.className = ""; this.value = ""; this.checked = false; this.disabled = false;
    this.parentNode = null; this._text = "";
  }
  get firstChild() { return this.children[0] || null; }
  get textContent() { return this.children.length ? this.children.map(c => c.textContent).join("") : this._text; }
  set textContent(v) { this.children = []; this._text = String(v == null ? "" : v); }
  appendChild(c) { if (c.parentNode) c.parentNode.removeChild(c); c.parentNode = this; this.children.push(c); return c; }
  removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) { this.children.splice(i, 1); c.parentNode = null; } return c; }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k === "value") this.value = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  removeAttribute(k) { delete this.attrs[k]; }
  hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k); }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  dispatch(ev, obj) { for (const fn of (this.listeners[ev] || [])) fn(Object.assign({ currentTarget: this, target: this, preventDefault() {}, stopPropagation() {} }, obj)); }
  click() { this.dispatch("click", {}); }
}

const IDS = ["health-dot", "health-text", "theme-toggle", "lock-btn", "auth-gate", "key-input", "connect-btn",
  "gate-msg", "copy-key-cmd", "app", "tab-chat", "tab-status", "tab-metrics", "tab-setup", "tab-models", "tab-bench",
  "panel-chat", "panel-status", "panel-metrics", "panel-setup", "panel-models", "panel-bench", "summary-cards",
  "status-msg", "copy-cards", "gpu-cards", "setup-meta", "setup-snippets", "hw-banner", "model-pills", "models-msg",
  "model-grid", "models-refresh", "models-stamp", "model-list-wrap", "bench-start", "bench-stop", "bench-refresh",
  "bench-msg", "bench-log", "bench-results", "mx-view-live", "mx-view-hour", "mx-dl-csv", "mx-dl-json", "mx-tiles",
  "mx-msg", "mx-charts", "mx-cards", "chat-log", "prompt-input", "send-btn", "stop-btn", "model-select",
  "effort-select", "chat-msg", "enter-send-chk", "composer-hint", "attach-preview", "img-lightbox", "lightbox-img",
  "lightbox-caption", "lightbox-close", "agent-composer-slot"];
const elems = {};
for (const id of IDS) {
  const tag = id.endsWith("-select") ? "SELECT" : (id.endsWith("-chk") || id.endsWith("-input") ? "INPUT" : "DIV");
  elems[id] = new N(tag);
  elems[id].id = id;
}

function makeStorage() {
  const map = new Map();
  return { getItem(k) { return map.has(k) ? map.get(k) : null; }, setItem(k, v) { map.set(String(k), String(v)); },
           removeItem(k) { map.delete(String(k)); } };
}

let statusCalls = 0;
let healthCalls = 0;
function fetch(url, opts) {
  if (url === "/ui/api/status") {
    statusCalls += 1;
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({
      schema_version: 1, mode: "single", credit: "B-Line", api_base_url: "http://127.0.0.1:8000/v1",
      key_file_path: "/home/u/.local/share/bline/api-key", waiting: 0, total_decode_tps: 0, copies: [], gpus: [] }) });
  }
  if (url === "/health") { healthCalls += 1; return Promise.resolve({ ok: true, status: 200 }); }
  if (url === "/v1/models") {
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ data: [
      { id: "qwen4-35b-a3b", owned_by: "xenithium", max_model_len: 262144,
        architecture: { input_modalities: ["text"] } }] }) });
  }
  if (url === "/ui/api/models") {
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({
      hardware: { cards: [], ram_available_gib: 64, ram_total_gib: 64, disk_free_gib: 200 }, models: [] }) });
  }
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
}

const docListeners = {};
const winListeners = {};
const document = {
  readyState: "complete", hidden: false,
  documentElement: new N("HTML"), body: new N("BODY"),
  getElementById: (id) => elems[id] || null,
  createElement: (t) => new N(t), createElementNS: (ns, t) => new N(t),
  createTextNode: (t) => { const n = new N("#TEXT"); n._text = String(t); return n; },
  createDocumentFragment: () => new N("#FRAG"),
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); }
};
const window = { document, addEventListener: (ev, fn) => { (winListeners[ev] = winListeners[ev] || []).push(fn); },
  matchMedia: () => ({ matches: false }), fetch: (u, o) => fetch(u, o), BLine: null, BLineCore: null };
global.window = window; global.document = document;
global.localStorage = makeStorage(); global.sessionStorage = makeStorage();
global.performance = { now: () => 1000 };
global.fetch = fetch; global.navigator = {};
global.AbortController = class { constructor() { this.signal = {}; } abort() {} };
global.Blob = class { constructor(p, o) { this.parts = p; this.type = (o && o.type) || ""; } };
global.URL = { createObjectURL: () => "blob:fake", revokeObjectURL: () => {} };

let tSeq = 0;
const pending = new Map();
const timerErrs = [];
global.setTimeout = (fn, ms) => { const id = ++tSeq; pending.set(id, { fn, ms: Number(ms) || 0 }); return id; };
global.clearTimeout = (id) => { pending.delete(id); };
global.setInterval = () => 0;

eval(appCode);

const settle = (ms) => new Promise(r => realSetTimeout(r, ms));
async function flush(rounds) {
  for (let i = 0; i < rounds; i++) {
    const due = Array.from(pending.entries());
    pending.clear();
    for (const [, t] of due) { try { t.fn(); } catch (e) { timerErrs.push(String(e)); } }
    await settle(5);
  }
}
function fireVisibility() { for (const fn of (docListeners.visibilitychange || [])) fn({}); }

(async function run() {
  const out = { pendingTimers: pending.size };
  const B = window.BLine;
  await B.verifyAndUnlock("fake-key-123");
  await settle(30);
  out.unlock_status_calls = statusCalls;
  out.unlock_started_a_poll = pending.size > 0;

  let mark = statusCalls;
  B.selectTab("chat");
  await flush(4);
  out.chat_tab_status_calls = statusCalls - mark;

  // c643 F4 guard: startPolling() called directly while the Chat tab is active must not even
  // schedule the 2 s timer (state.pollTimer stays null and no extra /ui/api/status call).
  B.startPolling();
  out.chat_startpolling_poll_timer = B.state.pollTimer;
  mark = statusCalls;
  await flush(4);
  out.chat_startpolling_status_calls = statusCalls - mark;

  mark = statusCalls;
  B.selectTab("status");
  await flush(4);
  out.status_tab_status_calls = statusCalls - mark;

  mark = statusCalls;
  B.selectTab("metrics");
  await flush(4);
  out.metrics_tab_status_calls = statusCalls - mark;

  document.hidden = true; fireVisibility();
  mark = statusCalls;
  await flush(4);
  out.hidden_status_calls = statusCalls - mark;

  document.hidden = false; fireVisibility();
  mark = statusCalls;
  await flush(4);
  out.return_while_on_metrics_status_calls = statusCalls - mark;

  mark = statusCalls;
  B.selectTab("setup");
  await flush(4);
  out.setup_tab_status_calls = statusCalls - mark;

  mark = statusCalls;
  B.selectTab("status");
  await flush(4);
  out.status_again_status_calls = statusCalls - mark;

  document.hidden = true; fireVisibility();
  document.hidden = false; fireVisibility();
  mark = statusCalls;
  await flush(4);
  out.visible_while_on_status_status_calls = statusCalls - mark;
  out.pending_after = pending.size;

  out.timer_errs = timerErrs;
  out.health_calls = healthCalls;
  console.log(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
"""
    ph = os.path.join(work, "c643_poll_harness.js")
    open(ph, "w", encoding="utf-8").write(poll_harness)
    r = subprocess.run(["node", ph, APP_JS], capture_output=True, text=True, timeout=40)
    check(S, "c643 F4: the app.js polling harness ran cleanly", r.returncode == 0, r.stderr[-400:])
    if r.returncode == 0:
        d = json.loads(r.stdout)
        check(S, "F4: unlock still fires the one-shot /ui/api/status but arms NO idle 2 s poll "
              "while the default Chat tab is active (the poll arms when Status becomes active)",
              d["unlock_status_calls"] >= 1 and d["unlock_started_a_poll"] is False, d)
        check(S, "F4: no /ui/api/status poll runs while the Chat tab is active",
              d["chat_tab_status_calls"] == 0, d)
        check(S, "F4: startPolling() while the Chat tab is active schedules no timer "
              "(state.pollTimer stays null, zero extra /ui/api/status calls)",
              d["chat_startpolling_poll_timer"] is None and d["chat_startpolling_status_calls"] == 0, d)
        check(S, "F4: the 2 s /ui/api/status poll DOES run while the Status tab is active",
              d["status_tab_status_calls"] >= 1, d)
        check(S, "F4: no /ui/api/status poll runs while the Metrics tab is active",
              d["metrics_tab_status_calls"] == 0, d)
        check(S, "F4: a hidden page runs no /ui/api/status poll",
              d["hidden_status_calls"] == 0, d)
        check(S, "F4: returning to the browser restarts status polling ONLY when Status is the active tab "
              "(here Metrics is active, so zero)", d["return_while_on_metrics_status_calls"] == 0, d)
        check(S, "F4: switching to Setup keeps its one-shot /ui/api/status and starts no 2 s poll "
              "(exactly one more call)", d["setup_tab_status_calls"] == 1, d)
        check(S, "F4: switching back to Status polls again", d["status_again_status_calls"] >= 1, d)
        check(S, "F4: unhiding while Status is active restarts the poll",
              d["visible_while_on_status_status_calls"] >= 1, d)
        check(S, "F4: the 10 s /health header check is untouched by the tab gating",
              d["health_calls"] >= 1 and not d["timer_errs"], (d["health_calls"], d["timer_errs"]))

    app_src = open(APP_JS, encoding="utf-8").read()
    check(S, "F4: app.js still keeps the 10 s /health interval and the one-shot checkStatusOnce on unlock",
          "setInterval(function () { if (!document.hidden) { checkHealth(); } }, 10000)" in app_src
          and app_src.count("checkStatusOnce();") >= 2)

    # (2) chat.js + agent.js + agent-web.js: F11a JS, c649 N4 chat_id (F12b successor), F13b
    #     skills_used, F20 badge + c649 N8.2b Plan-mode MCP omission.
    ui_harness = r"""
const fs = require("fs");
const realSetTimeout = setTimeout;
const appCode = fs.readFileSync(process.argv[2], "utf8");
const chatCode = fs.readFileSync(process.argv[3], "utf8");
const agentCode = fs.readFileSync(process.argv[4], "utf8");
const agentWebCode = fs.readFileSync(process.argv[5], "utf8");

class N {
  constructor(tag) {
    this.tagName = String(tag || "").toUpperCase();
    this.children = []; this.attrs = {}; this.listeners = {}; this.style = {};
    this.className = ""; this.value = ""; this.checked = false; this.disabled = false;
    this.parentNode = null; this._text = ""; this.id = "";
  }
  get firstChild() { return this.children[0] || null; }
  get nextSibling() {
    if (!this.parentNode) return null;
    const i = this.parentNode.children.indexOf(this);
    return i >= 0 && i + 1 < this.parentNode.children.length ? this.parentNode.children[i + 1] : null;
  }
  get textContent() { return this.children.length ? this.children.map(c => c.textContent).join("") : this._text; }
  set textContent(v) { this.children = []; this._text = String(v == null ? "" : v); }
  appendChild(c) {
    if (c.tagName === "#FRAG") { for (const ch of c.children.slice()) this.appendChild(ch); c.children = []; return c; }
    if (c.parentNode) c.parentNode.removeChild(c);
    c.parentNode = this; this.children.push(c);
    if (this.tagName === "SELECT" && c.tagName === "OPTION" && !this.value) this.value = c.value || c.textContent;
    return c;
  }
  insertBefore(c, ref) {
    if (!ref) return this.appendChild(c);
    const i = this.children.indexOf(ref);
    if (i < 0) return this.appendChild(c);
    if (c.parentNode) c.parentNode.removeChild(c);
    c.parentNode = this; this.children.splice(i, 0, c); return c;
  }
  removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) { this.children.splice(i, 1); c.parentNode = null; } return c; }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k === "value") this.value = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  removeAttribute(k) { delete this.attrs[k]; }
  hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k); }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  dispatch(ev, obj) { for (const fn of (this.listeners[ev] || [])) fn(Object.assign({ currentTarget: this, target: this, preventDefault() {}, stopPropagation() {} }, obj)); }
  click() { this.dispatch("click", {}); }
  focus() {}
  findAll(pred, out) { out = out || []; if (pred(this)) out.push(this); for (const c of this.children) c.findAll(pred, out); return out; }
  querySelector(sel) {
    if (sel.charAt(0) !== ".") return null;
    const cls = sel.slice(1);
    return this.findAll(n => String(n.className || "").split(/\s+/).indexOf(cls) >= 0)[0] || null;
  }
}

const IDS = ["health-dot", "health-text", "theme-toggle", "lock-btn", "auth-gate", "key-input", "connect-btn",
  "gate-msg", "copy-key-cmd", "app", "tab-chat", "tab-status", "tab-metrics", "tab-setup", "tab-models", "tab-bench",
  "panel-chat", "panel-status", "panel-metrics", "panel-setup", "panel-models", "panel-bench", "chat-shell",
  "chat-sidebar", "new-chat-btn", "chat-storage-badge", "chat-search-input", "chat-search-clear", "chat-list",
  "import-chat-btn", "import-chat-input", "export-all-btn", "clear-history-btn", "sidebar-toggle-btn",
  "chat-title-text", "ctx-meter", "ctx-meter-label", "ctx-meter-bar", "ctx-meter-fill", "chat-settings-btn",
  "export-md-btn", "export-json-btn", "chat-settings-panel", "preset-select", "save-preset-btn", "reset-preset-btn",
  "delete-preset-btn", "preset-save-row", "preset-name-input", "preset-save-confirm", "preset-save-cancel",
  "system-prompt-input", "param-temperature", "param-top-p", "param-max-tokens", "chat-log", "chat-composer",
  "composer-drop-hint", "model-select", "effort-select", "attach-file-btn", "file-input", "attach-btn",
  "image-input", "vision-note", "attach-preview", "agent-composer-slot", "prompt-input", "send-btn", "stop-btn",
  "composer-hint", "enter-send-chk", "chat-msg", "img-lightbox", "lightbox-img", "lightbox-caption",
  "lightbox-close", "summary-cards", "status-msg", "copy-cards", "gpu-cards", "mx-view-live", "mx-view-hour",
  "mx-dl-csv", "mx-dl-json", "mx-tiles", "mx-msg", "mx-charts", "mx-cards", "setup-meta", "setup-snippets",
  "hw-banner", "model-pills", "models-msg", "model-grid", "models-refresh", "models-stamp", "model-list-wrap",
  "bench-start", "bench-stop", "bench-refresh", "bench-msg", "bench-log", "bench-results",
  "agent-bar", "agent-mode-hint", "agent-ws-wrap", "agent-ws-select", "mode-chat", "mode-plan", "mode-ask",
  "skills-bar", "skills-chips"];
const elems = {};
for (const id of IDS) {
  const tag = id.endsWith("-select") ? "SELECT" : (id.endsWith("-chk") || id.endsWith("-input") ? "INPUT"
    : (id.indexOf("mode-") === 0 || id.endsWith("-btn") ? "BUTTON" : "DIV"));
  elems[id] = new N(tag);
  elems[id].id = id;
}

function makeStorage() {
  const map = new Map();
  return { getItem(k) { return map.has(k) ? map.get(k) : null; }, setItem(k, v) { map.set(String(k), String(v)); },
           removeItem(k) { map.delete(String(k)); } };
}

let fakeChatStream = [];
const agentTurnBodies = [];
const chatWrites = [];
const serverChats = new Map();
const AGENT_CONFIG = {
  schema_version: 1, enabled: true, modes: ["chat", "plan", "ask"], default_mode: "chat",
  workspaces: [{ id: "ws1", name: "WS1" }],
  tools: { workspace: ["list_dir", "read_file"], read_only: ["list_dir", "read_file"], write: [],
           web_fetch: true, web_search: "off", mcp: false, skills: true, run_code: false },
  limits: { max_rounds: 8, approval_timeout_s: 120, max_read_bytes: 262144, max_write_bytes: 262144 }
};
const AGENT_TURN_SSE = [
  'data: {"type":"turn_start","turn_id":"t1"}\n\n',
  'data: {"type":"tool_call","tool_call_id":"c1","name":"load_skill","arguments":{"skill":"demo-skill"}}\n\n',
  'data: {"type":"tool_result","tool_call_id":"c1","ok":true,"result":"loaded"}\n\n',
  'data: {"type":"delta","content":"Hello from the agent"}\n\n',
  'data: {"type":"turn_end","content":"Hello from the agent","finish_reason":"stop"}\n\n',
  'data: [DONE]\n\n'
];

function makeReader(chunks) {
  let idx = 0;
  return { read() {
    if (idx >= chunks.length) return Promise.resolve({ done: true, value: undefined });
    return Promise.resolve({ done: false, value: new TextEncoder().encode(chunks[idx++]) });
  } };
}

function fetch(url, opts) {
  const method = (opts && opts.method) || "GET";
  if (url === "/health") return Promise.resolve({ ok: true, status: 200 });
  if (url === "/v1/models") {
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ data: [
      { id: "qwen4-35b-a3b", owned_by: "xenithium", max_model_len: 262144,
        architecture: { input_modalities: ["text"] } }] }) });
  }
  if (url === "/ui/api/status") {
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({
      schema_version: 1, mode: "single", credit: "B-Line", api_base_url: "http://127.0.0.1:8000/v1",
      key_file_path: "/home/u/.local/share/bline/api-key", waiting: 0, total_decode_tps: 0, copies: [], gpus: [] }) });
  }
  if (url === "/ui/api/models") {
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({
      hardware: { cards: [], ram_available_gib: 64, ram_total_gib: 64, disk_free_gib: 200 },
      models: [{ id: "qwen4-35b-a3b", name: "Qwen4 35B", tier: "local", fit: { status: "fits", reasons: [] },
                 measured: false, measured_speeds: {} }] }) });
  }
  if (url === "/ui/api/agent/config") {
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(JSON.parse(JSON.stringify(AGENT_CONFIG))) });
  }
  if (url === "/ui/api/skills") {
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({
      schema_version: 1, enabled: true,
      skills: [{ slug: "demo-skill", name: "Demo Skill", description: "demo", version: "1", bytes: 10 }] }) });
  }
  if (url.indexOf("/ui/api/skills/") === 0) {
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({
      slug: "demo-skill", name: "Demo Skill", content: "# Demo\nDo the demo thing." }) });
  }
  if (url === "/ui/api/agent/turn") {
    agentTurnBodies.push(JSON.parse(opts.body));
    return Promise.resolve({ ok: true, status: 200, body: { getReader: () => makeReader(AGENT_TURN_SSE) } });
  }
  if (url === "/v1/chat/completions") {
    return Promise.resolve({ ok: true, status: 200, body: { getReader: () => makeReader(fakeChatStream) } });
  }
  if (url === "/ui/api/chats" || url.indexOf("/ui/api/chats?") === 0) {
    if (method === "GET") {
      const list = [];
      for (const c of serverChats.values()) {
        list.push({ id: c.id, rev: c.rev, title: c.title, model: c.model, updated_at: c.updated_at,
                    message_count: c.messages.length, preview: "" });
      }
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ schema_version: 1, storage: "disk", chats: list }) });
    }
    if (method === "POST") {
      const d = JSON.parse(opts.body);
      const id = d.id || ("c-" + String(serverChats.size + 1));
      const doc = Object.assign({ schema_version: 1, created_at: 1, updated_at: 1, preset_id: "default",
                                  system_prompt: "", params: {}, messages: [] }, d, { id, rev: 1 });
      serverChats.set(id, doc);
      chatWrites.push({ method: "POST", id, body: JSON.parse(JSON.stringify(doc)) });
      return Promise.resolve({ ok: true, status: 201, json: () => Promise.resolve(JSON.parse(JSON.stringify(doc))) });
    }
  }
  if (url.indexOf("/ui/api/chats/") === 0) {
    const id = decodeURIComponent(url.slice("/ui/api/chats/".length));
    if (method === "GET") {
      const c = serverChats.get(id);
      return c ? Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(JSON.parse(JSON.stringify(c))) })
               : Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({ error: { message: "nf" } }) });
    }
    if (method === "PUT") {
      const d = JSON.parse(opts.body);
      const prev = serverChats.get(id);
      const doc = Object.assign({}, prev || { id, created_at: 1 }, d,
                                { id, rev: (prev ? prev.rev : 0) + 1, updated_at: 2 });
      serverChats.set(id, doc);
      chatWrites.push({ method: "PUT", id, body: JSON.parse(JSON.stringify(doc)) });
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(JSON.parse(JSON.stringify(doc))) });
    }
  }
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
}

const docListeners = {};
const document = {
  readyState: "complete", hidden: false,
  documentElement: new N("HTML"), body: new N("BODY"),
  getElementById: (id) => elems[id] || null,
  createElement: (t) => new N(t), createElementNS: (ns, t) => new N(t),
  createTextNode: (t) => { const n = new N("#TEXT"); n._text = String(t); return n; },
  createDocumentFragment: () => new N("#FRAG"),
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); }
};
const window = { document, addEventListener() {}, matchMedia: () => ({ matches: false }),
  fetch: (u, o) => fetch(u, o), BLine: null, BLineCore: null };
global.window = window; global.document = document;
global.localStorage = makeStorage(); global.sessionStorage = makeStorage();
global.indexedDB = { open: () => { throw new Error("no idb"); } };
global.performance = { now: () => 1000 };
global.fetch = fetch; global.navigator = {};
global.AbortController = class { constructor() { this.signal = {}; } abort() {} };
global.Blob = class { constructor(p, o) { this.parts = p; this.type = (o && o.type) || ""; } };
global.URL = { createObjectURL: () => "blob:fake", revokeObjectURL: () => {} };

/* Timers are recorded, never auto-run: an auto-firing setTimeout would turn app.js's 2 s status poll
   into an immediate-reschedule busy loop. Nothing in the send/reload path under test needs a timer. */
let tSeq = 0;
const pending = new Map();
global.setInterval = () => 0;
global.setTimeout = (fn, ms) => { const id = ++tSeq; pending.set(id, { fn, ms: Number(ms) || 0 }); return id; };
global.clearTimeout = (id) => { pending.delete(id); };

eval(appCode);
eval(agentCode);
eval(agentWebCode);
eval(chatCode);

const settle = (ms) => new Promise(r => realSetTimeout(r, ms));
function lastWrite() { return chatWrites.length ? chatWrites[chatWrites.length - 1] : null; }
function pillsIn(root) {
  return root.findAll(n => String(n.className || "").split(/\s+/).indexOf("used-skill-pill") >= 0);
}

(async function run() {
  const out = {};
  const B = window.BLine;
  fakeChatStream = ['data: {"choices":[{"delta":{"content":"chat ok"}}]}\n\n', 'data: [DONE]\n\n'];
  await B.verifyAndUnlock("fake-key-123");
  await settle(40);
  out.agent_enabled = !!(B.agentState && B.agentState().enabled === true);
  out.skills_enabled = !!(B.skillsState && B.skillsState().enabled === true);
  out.chip_count = elems["skills-chips"].children.length;

  /* ---- F20: the mode badge names the capabilities the server actually enabled ---- */
  B.setAgentMode("plan");
  out.badge_plan = String(elems["agent-mode-hint"].textContent);
  out.badge_plan_class = String(elems["agent-mode-hint"].className);
  B.setAgentMode("ask");
  out.badge_ask = String(elems["agent-mode-hint"].textContent);
  B.setAgentMode("chat");
  out.badge_chat = String(elems["agent-mode-hint"].textContent);
  AGENT_CONFIG.tools.web_fetch = false; AGENT_CONFIG.tools.web_search = "off";
  AGENT_CONFIG.tools.skills = false; AGENT_CONFIG.tools.mcp = false;
  await B.refreshAgentConfig();
  B.setAgentMode("plan");
  out.badge_plan_bare = String(elems["agent-mode-hint"].textContent);
  AGENT_CONFIG.tools.web_fetch = true; AGENT_CONFIG.tools.skills = true; AGENT_CONFIG.tools.mcp = true;
  await B.refreshAgentConfig();
  B.setAgentMode("plan");
  out.badge_plan_full = String(elems["agent-mode-hint"].textContent);
  B.setAgentMode("ask");
  out.badge_ask_full = String(elems["agent-mode-hint"].textContent);
  B.setAgentMode("plan");

  /* ---- c649 N4 (F12b successor): from a BRAND-NEW empty chat (activeChat null, draft.id ""),
     Turn 1 must send a valid chat_id, persistChatTurn must save under that exact id, and Turn 2
     must reuse it -- chat-keyed approvals (WebApprovalGate) then never re-prompt. ---- */
  out.n4_start_no_active = !B.chatState.activeChat;
  out.n4_start_draft_empty = B.chatState.draft.id === "";
  /* F13b: the agent turn persists the skills it loaded mid-stream */
  elems["prompt-input"].value = "use the demo skill";
  await B.sendChat();
  await settle(60);
  const turn1 = agentTurnBodies.length ? agentTurnBodies[0] : null;
  out.agent_turn_count = agentTurnBodies.length;
  out.agent_turn_mode = turn1 ? turn1.mode : null;
  out.turn1_chat_id = (turn1 && typeof turn1.chat_id === "string") ? turn1.chat_id : null;
  out.turn1_chat_id_valid = /^c-[0-9]+-[0-9a-f]{8,}$/.test(String(out.turn1_chat_id));
  out.draft_id_after_turn1 = B.chatState.draft.id;
  const activeId = B.chatState.activeChat ? B.chatState.activeChat.id : null;
  const w1 = lastWrite();
  out.saved_chat_id = w1 ? w1.id : null;
  out.saved_id_equals_turn1 = !!(out.turn1_chat_id && w1 && w1.id === out.turn1_chat_id);
  const m1 = w1 && w1.body.messages && w1.body.messages[w1.body.messages.length - 1];
  out.agent_msg_skills_used = m1 && Array.isArray(m1.skills_used) ? m1.skills_used : null;
  out.agent_msg_role = m1 ? m1.role : null;

  /* ---- F12b: the next turn of that same saved chat must carry the very same id ---- */
  elems["prompt-input"].value = "again";
  await B.sendChat();
  await settle(60);
  const turn = agentTurnBodies.length > 1 ? agentTurnBodies[1] : null;
  out.agent_turn_count = agentTurnBodies.length;
  out.turn2_chat_id = (turn && typeof turn.chat_id === "string") ? turn.chat_id : null;
  out.turn2_matches_turn1 = !!(turn && out.turn1_chat_id && turn.chat_id === out.turn1_chat_id);
  out.agent_turn_chat_id = turn ? (typeof turn.chat_id) : "no-turn";
  out.chat_id_matches_active = !!(turn && activeId && turn.chat_id === activeId);

  /* ---- F13b: reloading the saved chat re-renders the Used skill pills ---- */
  await B.selectSavedChat(activeId);
  await settle(40);
  const reloaded = pillsIn(elems["chat-log"]);
  out.pills_after_reload = reloaded.length;
  out.pills = reloaded.map(n => [n.textContent, n.getAttribute("data-skill")]);
  out.saved_assistant_turns = (B.chatState.activeChat.messages || [])
    .filter(m => m && m.role === "assistant" && Array.isArray(m.skills_used) && m.skills_used.length).length;

  /* ---- F13b: the chat-mode completion path persists skills_used too ---- */
  B.newChat();
  await settle(20);
  const chips = elems["skills-chips"].children;
  if (chips.length) { chips[0].click(); }
  await settle(20);
  out.skill_selected = !!(B.skillsState && B.skillsState().selected["demo-skill"] === true);
  elems["prompt-input"].value = "second turn with a chip";
  await B.sendChat();
  await settle(60);
  const w2 = lastWrite();
  const m2 = w2 && w2.body.messages && w2.body.messages[w2.body.messages.length - 1];
  out.chat_mode_msg_skills_used = m2 && Array.isArray(m2.skills_used) ? m2.skills_used : null;

  /* ---- F11a: chat.js sanitizeExportText scrubs hyphenated and underscored tokens ---- */
  const toks = ["bline-0123456789abcdef0123456789abcdef", "sk-proj-abcdef1234567890",
                "sk-ant-api03-abcdef1234567890", "bline_abcdef1234567890", "sk_abcdef1234567890",
                "ghp_abcdef1234567890", "hf_abcdef1234567890"];
  const scrubbed = B.sanitizeExportText("keys: " + toks.join(" "));
  out.scrubbed = scrubbed;
  out.redaction_count = scrubbed.split("(redacted)").length - 1;
  out.leaked = toks.filter(t => scrubbed.indexOf(t) >= 0);

  console.log(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
"""
    uh = os.path.join(work, "c643_ui_harness.js")
    open(uh, "w", encoding="utf-8").write(ui_harness)
    r = subprocess.run(["node", uh, APP_JS, CHAT_JS, AGENT_JS, AGENT_WEB_JS],
                       capture_output=True, text=True, timeout=60)
    check(S, "c643 F11a/F12b/F13b/F20: the chat+agent DOM harness ran cleanly", r.returncode == 0, r.stderr[-600:])
    if r.returncode == 0:
        d = json.loads(r.stdout)
        check(S, "c643 harness baseline: agent config and SKILL.md chips are live in this harness",
              d["agent_enabled"] is True and d["skills_enabled"] is True and d["chip_count"] >= 1, d)
        check(S, "F20: the Plan badge names the enabled capabilities (workspace, web, skills) instead of "
              "workspace files only",
              "workspace" in d["badge_plan"] and "web" in d["badge_plan"] and "skills" in d["badge_plan"]
              and d["badge_plan"] != "Read-only workspace tools (cannot edit files)", d["badge_plan"])
        check(S, "c649 N8.2b: the Plan badge omits MCP even when the server says MCP is on (MCP tools are "
              "Ask-only) while still listing workspace, web and skills, and drops every capability when "
              "none is enabled",
              "workspace" in d["badge_plan_full"] and "web" in d["badge_plan_full"]
              and "skills" in d["badge_plan_full"] and "MCP" not in d["badge_plan_full"]
              and "web" not in d["badge_plan_bare"] and "skills" not in d["badge_plan_bare"],
              (d["badge_plan_full"], d["badge_plan_bare"]))
        check(S, "c649 N8.2b: the Ask badge still lists MCP when the server says it is on, and keeps its "
              "approve-before-write wording",
              "Approve diff" in d["badge_ask_full"] and "skills" in d["badge_ask_full"]
              and "MCP" in d["badge_ask_full"], d["badge_ask_full"])
        check(S, "F20: Chat mode still says it has no tools", d["badge_chat"] == "Plain chat (no tools)",
              d["badge_chat"])
        check(S, "c649 N4: a brand-new chat's Turn 1 sends a valid chat_id (c-<ms>-<hex8>), the draft "
              "keeps id '' for the next new chat, and persistChatTurn saves under that exact id",
              d["n4_start_no_active"] is True and d["n4_start_draft_empty"] is True
              and d["agent_turn_count"] == 2
              and d["turn1_chat_id_valid"] is True
              and d["draft_id_after_turn1"] == ""
              and d["saved_id_equals_turn1"] is True, d)
        check(S, "c649 N4: Turn 2 of the same chat reuses Turn 1's exact chat_id (F12b: the agent turn "
              "carries the active chat's id, so chat-keyed approvals never re-prompt)",
              d["turn2_matches_turn1"] is True and d["chat_id_matches_active"] is True
              and d["agent_turn_chat_id"] == "string", d)
        check(S, "F13b: the agent-mode assistant message is saved with skills_used (the load_skill slug)",
              d["agent_msg_role"] == "assistant" and d["agent_msg_skills_used"] == ["demo-skill"],
              d["agent_msg_skills_used"])
        check(S, "F13b: reloading the saved chat re-renders one Used skill pill per saved assistant turn",
              d["pills_after_reload"] >= 1
              and all(p[0] == "Used skill: demo-skill" and p[1] == "demo-skill" for p in d["pills"])
              and d["pills_after_reload"] == d["saved_assistant_turns"],
              (d["pills_after_reload"], d["saved_assistant_turns"], d["pills"]))
        check(S, "F13b: the chat-mode completion path also saves skills_used for the selected chip",
              d["skill_selected"] is True and d["chat_mode_msg_skills_used"] == ["demo-skill"],
              d["chat_mode_msg_skills_used"])
        check(S, "F11a: chat.js sanitizeExportText redacts all 7 bline-/sk-/ghp_/hf_ tokens, hyphen and "
              "underscore alike", d["leaked"] == [] and d["redaction_count"] == 7,
              (d["leaked"], d["redaction_count"], d["scrubbed"]))

    chat_src = open(CHAT_JS, encoding="utf-8").read()
    check(S, "F13b: all three assistant-message push sites (agent complete, chat complete, AbortError "
          "partial save) persist skills_used", chat_src.count("skills_used: usedSlugsOf(usedSkills)") == 3,
          chat_src.count("skills_used: usedSlugsOf(usedSkills)"))
    ui_files = sorted(f for f in os.listdir(UI_DIR) if f.endswith(".js"))
    sinks = []
    for f in ui_files:
        src = open(os.path.join(UI_DIR, f), encoding="utf-8").read()
        code = re.sub(r"/\*.*?\*/", " ", src, flags=re.S)                       # comments may name the
        code = re.sub(r"^\s*//.*$", " ", code, flags=re.M)                     # sinks they forbid
        if re.search(r"\b(innerHTML|outerHTML|insertAdjacentHTML|document\.write|createContextualFragment)\b", code):
            sinks.append(f)
        if re.search(r"\b(eval|Function)\s*\(", code):
            sinks.append(f + "(eval)")
        if re.search(r"\son[a-z]+\s*=\s*[\"']", code):
            sinks.append(f + "(on*=)")
    check(S, "F20 hygiene: zero innerHTML/outerHTML/eval/new Function/inline on*= in every scripts/ui/*.js",
          not sinks, (ui_files, sinks))


def ref_quantile(q, bounds, counts):
    """An independent histogram_quantile (cumulative form, bisect), to compare LIB.hist_quantile with."""
    import bisect
    import itertools
    cum = list(itertools.accumulate(counts))
    total = cum[-1]
    if total <= 0:
        return None
    rank = q * total
    b = bisect.bisect_left(cum, rank)
    if b >= len(bounds):
        return bounds[-1]
    lower = bounds[b - 1] if b > 0 else 0.0
    prev = cum[b - 1] if b > 0 else 0
    return lower + (bounds[b] - lower) * (rank - prev) / (cum[b] - prev)


def cpp_bounds(name):
    """The bounds of one layout in include/xenithium/core/engine.hpp (kBoundsItl, ...), as the C++ server exports them."""
    txt = open(os.path.join(HERE, "..", "..", "include", "xenithium", "core", "engine.hpp"), encoding="utf-8").read()
    m = re.search(r"inline constexpr double %s\[\] = \{([^}]*)\};" % name, txt)
    return [float(x) for x in re.findall(r"[0-9.]+(?:e-?[0-9]+)?", re.sub(r"//[^\n]*", "", m.group(1)))] if m else []


def cum_text(name, bounds, counts, model="m", extra=""):
    """Prometheus text of one histogram from per-bucket counts (as the C++ server writes it)."""
    out, run = [], 0
    for i, le in enumerate(bounds + [None]):
        run += counts[i]
        out.append('%s_bucket{model_name="%s",le="%s"} %d' % (name, model, "+Inf" if le is None else "%.10g" % le, run))
    out.append('%s_sum{model_name="%s"} %.9g' % (name, model, 0.01 * run))
    out.append('%s_count{model_name="%s"} %d' % (name, model, run))
    return "\n".join(out) + "\n" + extra


def sec_latency(work):
    S = "latency"
    import random
    ITL = "vllm:inter_token_latency_seconds"
    TTFT = "vllm:time_to_first_token_seconds"

    # --- bucket layouts: the C++ layouts, parsed from engine.hpp, against the vLLM values they must contain
    itl_b, ttft_b = cpp_bounds("kBoundsItl"), cpp_bounds("kBoundsTtft")
    vllm_itl = [0.01, 0.025, 0.05, 0.075, 0.1, 0.15, 0.2, 0.3, 0.4, 0.5, 0.75, 1, 2.5, 5, 7.5, 10, 20, 40, 80]
    vllm_ttft = [0.001, 0.005, 0.01, 0.02, 0.04, 0.06, 0.08, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 7.5, 10, 20, 40, 80, 160, 640, 2560]
    check(S, "layouts: engine.hpp's ITL and TTFT bounds parsed (66 and 48), strictly increasing, every vLLM le and every 1 ms bound 20-50 present",
          len(itl_b) == 66 and len(ttft_b) == 48 and itl_b == sorted(set(itl_b)) and ttft_b == sorted(set(ttft_b))
          and set(vllm_itl) <= set(itl_b) and set(vllm_ttft) <= set(ttft_b)
          and all(round(0.001 * k, 3) in itl_b for k in range(20, 51)), (len(itl_b), len(ttft_b)))

    # --- parse_prometheus_ext
    counts = [0] * (len(itl_b) + 1)
    counts[7], counts[8], counts[9], counts[12] = 10, 40, 30, 20
    txt = (cum_text(ITL, itl_b, counts) + cum_text(TTFT, ttft_b, [0] * 8 + [5, 5] + [0] * (len(ttft_b) - 9))
           + 'vllm:request_success_total{model_name="m",finished_reason="stop"} 7\nvllm:request_success_total{model_name="m",finished_reason="length"} 3\n'
           + 'xenithium:requests_ended_total{model_name="m",finished_reason="stop"} 99\n')
    flat, hists, fin = LIB.parse_prometheus_ext(txt)
    check(S, "parse: flat dict as before (counts summed), histograms with finite bounds + cumulative counts + sum + count",
          flat[ITL + "_count"] == 100 and hists["itl"]["bounds"] == itl_b and hists["itl"]["cum"][-1] == 100
          and len(hists["itl"]["cum"]) == len(itl_b) + 1 and hists["itl"]["count"] == 100 and "ttft" in hists
          and LIB.MetricsHistory._bucket_counts(hists["itl"]) == counts, hists["itl"]["cum"][:12])
    check(S, "parse: finish reasons from vllm:request_success_total (not the xenithium one)", fin == {"stop": 7.0, "length": 3.0}, fin)
    bad = LIB.parse_prometheus_ext(ITL + '_bucket{le="0.1"} 5\n' + ITL + '_bucket{le="+Inf"} 3\n')
    check(S, "parse: a histogram whose counts go down, or without +Inf, is left out",
          bad[1] == {} and LIB.parse_prometheus_ext(ITL + '_bucket{le="0.1"} 5\n')[1] == {})
    check(S, "parse: label noise: a hostile model_name with le= inside is data, the real le still read",
          LIB.parse_prometheus_ext('%s_bucket{model_name="a,le=\\"9\\"",le="0.5"} 4\n%s_bucket{model_name="a",le="+Inf"} 4\n' % (ITL, ITL))[1].get("itl", {}).get("bounds") == [0.5])

    # --- percentile math against the reference, and against the true quantile of the samples
    rng = random.Random(590)
    bad_ref, bad_true, n_cases = 0, 0, 0
    for case in range(300):
        mu, sg = rng.uniform(-6.5, -2.5), rng.uniform(0.2, 1.2)
        n = rng.choice([30, 300, 3000, 20000])
        xs = sorted(rng.lognormvariate(mu, sg) for _ in range(n))
        cnt = [0] * (len(itl_b) + 1)
        import bisect
        for x in xs:
            cnt[bisect.bisect_left(itl_b, x)] += 1
        for q in (0.5, 0.9, 0.99):
            got, ref = LIB.hist_quantile(q, itl_b, cnt), ref_quantile(q, itl_b, cnt)
            true = xs[min(n - 1, max(0, int(math.ceil(q * n)) - 1))]
            i = bisect.bisect_left(itl_b, true)
            lo, hi = (itl_b[i - 1] if i > 0 else 0.0), (itl_b[i] if i < len(itl_b) else itl_b[-1])
            n_cases += 1
            if got is None or abs(got - ref) > 1e-12 * max(1.0, abs(ref)):
                bad_ref += 1
            # the estimate sits in the bucket that holds the true quantile (or a neighbour when the rank is on an edge)
            if got is None or not (lo - 1e-12 <= got <= hi + 1e-12 or abs(got - true) <= (hi - lo)):
                bad_true += 1
    check(S, "quantile: %d cases (300 random distributions x p50 / p90 / p99, 30 to 20,000 samples): equal to the independent reference" % n_cases,
          bad_ref == 0, bad_ref)
    check(S, "quantile: ... and within the bucket (or one bucket width) of the true sample quantile", bad_true == 0, bad_true)
    check(S, "quantile: edges: no observations -> None; all in +Inf -> highest bound; first bucket interpolates from 0; wrong length -> None",
          LIB.hist_quantile(0.5, [1.0, 2.0], [0, 0, 0]) is None and LIB.hist_quantile(0.5, [1.0, 2.0], [0, 0, 5]) == 2.0
          and LIB.hist_quantile(0.5, [1.0, 2.0], [4, 0, 0]) == 0.5 and LIB.hist_quantile(0.5, [1.0], [1, 2, 3]) is None
          and LIB.hist_quantile(0.99, [1.0, 2.0], [0, 10, 0]) == 1.99, LIB.hist_quantile(0.99, [1.0, 2.0], [0, 10, 0]))

    # --- MetricsHistory with synthetic cumulative histograms: windows, merges, resets, ratios, finish rates
    state = {"c": []}
    hist = LIB.MetricsHistory(lambda: (state["c"], 0), sysfs_root="", proc_root="", interval_s=2.0, window_s=600.0, idle_s=30.0)
    bnds = [0.005, 0.01, 0.02]

    def hh(cumvec, total_sum=None):
        return {"bounds": bnds, "cum": cumvec, "sum": float(total_sum if total_sum is not None else 0.01 * cumvec[-1]), "count": float(cumvec[-1])}

    def mm(t, **kw):
        d = {LIB.GENERATION_METRIC: 100.0 * t, LIB.PROMPT_METRIC: 500.0 * t, LIB.PREFIX_QUERIES_METRIC: 1000.0 * t,
             LIB.PREFIX_HITS_METRIC: 250.0 * t, LIB.SPEC_DRAFT_TOKENS_METRIC: 40.0 * t, LIB.SPEC_ACCEPTED_METRIC: 30.0 * t,
             LIB.SPEC_DRAFTS_METRIC: 10.0 * t, LIB.QUEUE_COUNT_METRIC: 3.0 * t}
        d.update(kw)
        return d

    # per 2 s: 100 observations: 20 in <=5 ms, 50 in <=10 ms, 30 in <=20 ms
    def hist_at(k):
        return {"itl": hh([20 * k, 70 * k, 100 * k, 100 * k])}

    state["c"] = [("a", True, mm(0.0), hist_at(0), {"stop": 0.0, "length": 0.0})]
    s0 = hist.sample_once(now=0.0)
    check(S, "history: first sample: lat entries None (no histogram delta yet), no ratio", s0["lat"]["itl"] is None or s0["lat"]["itl"]["n"] == 0, s0["lat"]["itl"])
    state["c"] = [("a", True, mm(2.0), hist_at(1), {"stop": 3.0, "length": 1.0})]
    s1 = hist.sample_once(now=2.0)
    exp = [ref_quantile(q, bnds, [20, 50, 30, 0]) for q in (0.5, 0.9, 0.99)]
    l = s1["lat"]["itl"]
    check(S, "history: one interval's delta -> n 100 and p50 / p90 / p99 equal the reference",
          l["n"] == 100 and [l["p50"], l["p90"], l["p99"]] == [round(v, 6) for v in exp], (l, exp))
    c = s1["copies"][0]
    check(S, "history: prompt 500 tok/s, prefix hit 25 %, drafter acceptance 75 %, 3 started/s, finish rates stop 1.5 / length 0.5 per s",
          c["prompt_tps"] == 500.0 and c["prefix_hit_pct"] == 25.0 and c["spec_accept_pct"] == 75.0 and c["started_ps"] == 3.0
          and c["finish_ps"] == {"length": 0.5, "stop": 1.5}, c)
    for k in range(2, 20):
        state["c"] = [("a", True, mm(2.0 * k), hist_at(k), {"stop": 3.0 * k, "length": float(k)})]
        s = hist.sample_once(now=2.0 * k)
    l = s["lat"]["itl"]
    check(S, "history: a trailing window of 15 readings: n 1500 (15 x 100), the same percentiles (the window forgets older readings)",
          l["n"] == 1500 and l["p50"] == round(exp[0], 6), l)
    # the traffic changes: all observations <= 5 ms
    for k in range(20, 40):
        base = hist_at(19)["itl"]["cum"]
        extra = 100 * (k - 19)
        state["c"] = [("a", True, mm(2.0 * k), {"itl": hh([base[0] + extra, base[1] + extra, base[2] + extra, base[3] + extra])}, {"stop": 3.0 * k, "length": float(k)})]
        s = hist.sample_once(now=2.0 * k)
    check(S, "history: after the change, 15 readings later p99 <= 5 ms (the old traffic is out of the window)",
          s["lat"]["itl"]["p99"] <= 0.005 and s["lat"]["itl"]["n"] == 1500, s["lat"]["itl"])
    # a restart (counters back to 0): that reading has no delta; the window keeps its earlier readings
    state["c"] = [("a", True, mm(2.0), {"itl": hh([5, 5, 5, 5])}, {"stop": 1.0, "length": 0.0})]
    s = hist.sample_once(now=80.0)
    check(S, "history: a restart (counters went back): no delta from it, no negative count anywhere, no rate",
          s["lat"]["itl"]["n"] == 1400 and s["copies"][0]["tps"] is None and s["copies"][0]["prefix_hit_pct"] is not None
          and all(v is None for v in (s["copies"][0]["finish_ps"] or {}).values()), s["lat"]["itl"])
    # a pause longer than 3 intervals clears every window
    state["c"] = [("a", True, mm(3.0), {"itl": hh([10, 10, 10, 10])}, {"stop": 2.0, "length": 0.0})]
    s = hist.sample_once(now=200.0)
    check(S, "history: after a pause the windows start again (n 0, no percentile), the sample is a gap",
          s["gap"] is True and s["lat"]["itl"]["n"] == 0 and s["lat"]["itl"]["p50"] is None, s["lat"]["itl"])
    # two copies are merged (summed) when their bounds agree; a different layout is not mixed in
    h2 = LIB.MetricsHistory(lambda: (state["c"], 0), sysfs_root="", proc_root="", interval_s=2.0)
    state["c"] = [("a", True, mm(0), {"itl": hh([0, 0, 0, 0])}, {}), ("b", True, mm(0), {"itl": hh([0, 0, 0, 0])}, {})]
    h2.sample_once(now=0.0)
    other = {"bounds": [0.001], "cum": [3, 3], "sum": 0.0, "count": 3.0}
    state["c"] = [("a", True, mm(2), {"itl": hh([10, 10, 10, 10])}, {}), ("b", True, mm(2), {"itl": hh([0, 10, 10, 10])}, {}),
                  ("c", True, mm(2), {"itl": other}, {})]
    s = h2.sample_once(now=2.0)
    check(S, "history: two copies' deltas add up (n 20: 10 in <=5 ms + 10 in <=10 ms); a copy with other bounds is not mixed in",
          s["lat"]["itl"]["n"] == 20 and s["lat"]["itl"]["p50"] == round(ref_quantile(0.5, bnds, [10, 10, 0, 0]), 6), s["lat"]["itl"])
    check(S, "history: an old server without histograms: lat None for every key, new fields null, no error",
          LIB.MetricsHistory(lambda: ([("o", True, {LIB.GENERATION_METRIC: 5.0})], 0), sysfs_root="", proc_root="").sample_once(now=1.0)["lat"]
          == {k: None for k in LIB.LAT_KEYS})

    # --- the hour view: one reading per 10 s, bounded, lat over the last 6 readings
    state["c"] = []
    hr = LIB.MetricsHistory(lambda: (state["c"], 0), sysfs_root="", proc_root="", interval_s=2.0, window_s=600.0)
    check(S, "hour: 360 readings of 10 s (capacity 360, window 3600 s)", hr.coarse_capacity == 360 and hr.coarse_s == 10.0 and hr.coarse_window_s == 3600.0)
    for i in range(0, 3001):   # 6000 s = 100 min of readings, 2 s apart
        t = 2.0 * i
        state["c"] = [("a", True, mm(t, **{"vllm:num_requests_running": 4.0}), hist_at(i), {"stop": 1.0 * i, "length": 0.0})]
        hr.sample_once(now=t)
    snap = hr.snapshot(view="hour")
    live = hr.snapshot()
    check(S, "hour: 100 min of 2 s readings -> 300 live readings and exactly 360 hour readings (bounded), view / interval / window labelled",
          len(live["samples"]) == 300 and len(snap["samples"]) == 360 and snap["view"] == "hour" and snap["interval_s"] == 10.0
          and snap["window_s"] == 3600.0 and snap["capacity"] == 360 and live["view"] == "live" and snap["lat_window_s"] == 60.0
          and live["lat_window_s"] == 30.0, (len(snap["samples"]), snap["seq"]))
    h1 = snap["samples"][-1]
    check(S, "hour: a reading is the mean of its 5 live readings (tok/s 100, running 4), counters as the last value, lat over the last 60 s (n 3000)",
          h1["copies"][0]["tps"] == 100.0 and h1["copies"][0]["running"] == 4.0 and h1["copies"][0]["finish_ps"]["stop"] == 0.5 and h1["lat"]["itl"]["n"] == 3000
          and h1["lat"]["itl"]["p50"] == round(exp[0], 6) and h1["gap"] is False and h1["copies"][0]["prefix_hit_pct"] == 25.0, h1)
    check(S, "hour: readings numbered, 10 s apart, since= gives the newer ones only",
          [x["seq"] for x in hr.snapshot(since=snap["seq"] - 2, view="hour")["samples"]] == [snap["seq"] - 1, snap["seq"]]
          and abs(snap["samples"][-1]["t"] - snap["samples"][-2]["t"] - 10.0) < 2.01)
    import tracemalloc
    tracemalloc.start()
    st0 = tracemalloc.take_snapshot()
    mem = LIB.MetricsHistory(lambda: (state["c"], 0), sysfs_root="", proc_root="", interval_s=2.0)
    cards16 = [{"card": i, "power_w": 200.5, "busy_pct": 97.5, "freq_mhz": 2800, "temp_c": 70.5, "vram_used_gib": 29.95} for i in range(16)]
    mem.gpu.read = lambda now, gap=None: ([], [dict(c) for c in cards16])
    for i in range(3001):
        t = 2.0 * i
        state["c"] = [("copy%d" % j, True, mm(t), hist_at(i), {"stop": 1.0 * i, "length": 0.5 * i}) for j in range(4)]
        mem.sample_once(now=t)
    cur = tracemalloc.take_snapshot()
    used = sum(x.size_diff for x in cur.compare_to(st0, "filename"))
    tracemalloc.stop()
    full = len(json.dumps(mem.snapshot(view="hour")))
    print("MEASURE  both rings full (300 live + 360 hour readings, 4 copies + 16 cards): %.2f MiB in Python; the hour view as one JSON answer %d KiB" % (used / 1048576.0, full // 1024))
    check(S, "hour: memory with both rings full and 100 min of traffic stays bounded (< 16 MiB; 300 + 360 readings of 4 copies + 16 cards)", used < 16 * 1048576, used)
    # idle stop flushes the unfinished hour reading
    fl = LIB.MetricsHistory(lambda: ([("a", True, mm(1.0), hist_at(0), {})], 0), sysfs_root="", proc_root="", interval_s=0.2, idle_s=1.0, coarse_s=5.0)
    fl.read()
    time.sleep(0.9)
    check(S, "hour: the sampler thread's idle exit flushes the unfinished reading into the hour view",
          poll(lambda: fl.thread is None, timeout=5) and len(fl.snapshot(view="hour")["samples"]) >= 1, len(fl.snapshot(view="hour")["samples"]))
    fl.stop()
    check(S, "parse_view: view=hour -> hour; anything else (missing, Hour, hour2, x=view=hour) -> live",
          LIB.parse_view("view=hour") == "hour" and LIB.parse_view("since=3&view=hour") == "hour"
          and all(LIB.parse_view(q) == "live" for q in ("", "view=", "view=Hour", "view=hour2", "x=view=hour", "view=live", "view=../x")))

    # --- the route: key, headers, the new fields from the fake's histograms, the hour view
    pa, _ = fake("la", extra=["--rich-metrics"])
    err = os.path.join(work, "router-latency.err")
    rp, rproc = start_router([pa], extra=["--sysfs", "", "--procfs", "", "--health-interval", "300", "--metrics-interval", "0.5",
                                          "--metrics-idle", "3", "--metrics-coarse", "1"], errpath=err)
    check(S, "route hour: no key -> 401; key in the query -> 401",
          req(rp, "GET", "/ui/api/metrics?view=hour")[0] == 401 and req(rp, "GET", "/ui/api/metrics?view=hour&key=" + KEY)[0] == 401)
    st, h, body = req(rp, "GET", "/ui/api/metrics?view=hour", key=KEY)
    check(S, "route hour: 200 with the same headers and unchanged CSP; view hour, 3600 s window",
          st == 200 and h.get("content-security-policy") == LIB.CSP and h.get("cache-control") == "no-store"
          and json.loads(body)["view"] == "hour" and json.loads(body)["window_s"] == 3600.0, (st, h))

    def ready():
        st, _, b = req(rp, "GET", "/ui/api/metrics", key=KEY)
        d = json.loads(b) if st == 200 else None
        if not d or len(d["samples"]) < 40:
            return None
        return d if d["samples"][-1]["lat"]["itl"] and d["samples"][-1]["lat"]["itl"]["n"] > 0 else None

    d = poll(ready, timeout=40, every=0.5)
    last = d["samples"][-1] if d else {}
    # the fake: ITL shares [.0, .1, .4, .3, .15, .04, .01, 0] over [.001 .005 .008 .01 .02 .1 1]; the percentiles of any window
    fb = [0.001, 0.005, 0.008, 0.01, 0.02, 0.1, 1.0]
    fc = [0.0, 0.1, 0.4, 0.3, 0.15, 0.04, 0.01, 0.0]
    want = [ref_quantile(q, fb, fc) for q in (0.5, 0.9, 0.99)]
    got = [last["lat"]["itl"][k] for k in ("p50", "p90", "p99")] if d else []
    check(S, "route: ITL percentiles from the fake's histogram deltas equal the reference within 3 % (rounding of counts)",
          d is not None and all(abs(g - w) <= 0.03 * w for g, w in zip(got, want)), (got, want))
    tb = [0.05, 0.1, 0.25, 0.5, 1.0, 2.5]
    tc = [0.1, 0.3, 0.3, 0.2, 0.06, 0.03, 0.01]
    gotp = last["lat"]["ttft"] if d else {}
    check(S, "route: TTFT (2 requests/s) p50 within 12 % of the reference over its trailing window (a small count: 15 readings x 1 request)",
          d is not None and gotp.get("n", 0) >= 4 and abs(gotp["p50"] - ref_quantile(0.5, tb, tc)) <= 0.12 * ref_quantile(0.5, tb, tc) + 0.05, gotp)
    cc = last["copies"][0] if d else {}
    check(S, "route: prompt 1500 tok/s, prefix hits 60 %, acceptance 66.7 %, 2 started/s, finish stop 1.2 + length 0.6 per s",
          d is not None and 1350 < cc["prompt_tps"] < 1650 and 58 <= cc["prefix_hit_pct"] <= 62 and 65 <= cc["spec_accept_pct"] <= 68
          and 1.5 < cc["started_ps"] < 2.5 and abs(cc["finish_ps"]["stop"] - 1.2) < 0.05 and abs(cc["finish_ps"]["length"] - 0.6) < 0.05, cc)
    check(S, "route: plen / glen percentiles are token counts (p50 prompt between 100 and 10000)",
          d is not None and 100 <= last["lat"]["plen"]["p50"] <= 10000 and last["lat"]["glen"]["p99"] >= 100, last.get("lat", {}).get("plen"))
    time.sleep(1.2)
    hd = None
    for _ in range(40):
        st, _, b = req(rp, "GET", "/ui/api/metrics?view=hour", key=KEY)
        hd = json.loads(b)
        if len(hd["samples"]) >= 3:
            break
        time.sleep(0.5)
    check(S, "route hour: readings arrive (coarse 1 s here), numbered, with lat and the same copies",
          len(hd["samples"]) >= 3 and hd["samples"][-1]["seq"] >= 3 and hd["samples"][-1]["lat"]["itl"] is not None
          and hd["samples"][-1]["copies"][0]["name"] == "copy1", hd["seq"])
    st, _, b = req(rp, "GET", "/ui/api/metrics?view=hour&since=%d" % hd["seq"], key=KEY)
    check(S, "route hour: since= works on the hour numbering", st == 200 and all(x["seq"] > hd["seq"] for x in json.loads(b)["samples"]))
    st, _, b = req(rp, "GET", "/ui/api/metrics?view=<script>", key=KEY)
    check(S, "route: an odd view value is the live view", st == 200 and json.loads(b)["view"] == "live")
    logs = open(err).read()
    check(S, "route: the log has no query and no key", "view=" not in logs and KEY not in logs, logs[-200:])

    # --- the page: charts, download, escaping
    html = open(INDEX, encoding="utf-8").read()
    app_js = open(APP_JS, encoding="utf-8").read()
    ids = re.findall(r'\{ id: "([a-z0-9]+)", title: ', app_js)
    for want_id in ("ttft", "itl", "e2e", "queue", "pfdec", "prefix", "accept", "rate", "ended", "plen", "glen", "temp"):
        check(S, "page: chart %s defined" % want_id, want_id in ids, ids)
    check(S, "page: 21 charts in all (the 9 of c583 + 12)", len(ids) == 21, len(ids))
    check(S, "page: requests started / ended and prefill speed are trailing-window averages and say so",
          "function mxTrail(" in app_js and app_js.count("mxTrail(function") >= 3 and "smoothed as a trailing 30 s average" in app_js)
    check(S, "page: a Last 10 min / Last hour switch and CSV / JSON download buttons",
          all(x in html for x in ('id="mx-view-live"', 'id="mx-view-hour"', 'id="mx-dl-csv"', 'id="mx-dl-json"')))
    check(S, "page: the download is built in the page (Blob + object URL + download attribute), no fetch, no data: URL, no new network use",
          "URL.createObjectURL(blob)" in app_js and "a.download =" in app_js and
          "data:text" not in app_js and "window.open" not in app_js)
    check(S, "page: the series colours of the new charts are the same 8 validated slots (no new colour in the Metrics code)",
          len(re.findall(r"--mx-s[1-8]:", html)) == 8 + 8 + 8 and "--mx-s9" not in html)
    check(S, "page: the lat series are three (p50 / p90 / p99) so each of those charts has a legend and a table", "mxPct3" in app_js and 'q[0], q[1], q[2]' in app_js)
    import shutil
    if shutil.which("node") is None:
        print("SKIP  latency  page: CSV escaping in node (node is not installed here)")
        return
    m = re.search(r"  function csvCell\(v\) \{.*?\n  \}\n", app_js, re.S)
    code = m.group(0) + """
var cases = [["=SUM(A1)", "'=SUM(A1)"], ["+1+1", "'+1+1"], ["-2", "'-2"], ["@x", "'@x"], ["a,b", '"a,b"'], ['q"r', '"q""r"'], ["l1\\nl2", '"l1\\nl2"'],
  ["plain", "plain"], [12.5, "12.5"], [null, ""], [undefined, ""], [NaN, ""], ["<img src=x onerror=alert(1)>", "<img src=x onerror=alert(1)>"], ["\\t=1", "'\\t=1"]];
var bad = cases.filter(function (c) { return csvCell(c[0]) !== c[1]; });
console.log(JSON.stringify(bad));
"""
    path = os.path.join(work, "csvcell.js")
    open(path, "w").write(code)
    r = subprocess.run(["node", path], capture_output=True, text=True, timeout=20)
    check(S, "page: csvCell: formula-looking names get a leading ', commas / quotes / newlines are quoted, null and NaN are empty, markup stays text",
          r.returncode == 0 and r.stdout.strip() == "[]", (r.stdout, r.stderr))


def sec_ux(work):
    S = "ux"
    import shutil
    if shutil.which("node") is None:
        print("SKIP  ux  DOM/JS checks in node (node is not installed here)")
        return
    for asset in (THEME_JS, APP_JS, AGENT_JS, AGENT_WEB_JS, CHAT_JS):
        r = subprocess.run(["node", "--check", asset], capture_output=True, text=True, timeout=10)
        check(S, "node --check %s" % os.path.basename(asset), r.returncode == 0, r.stderr[-200:])

    harness = r"""
const fs = require("fs");
const realSetTimeout = setTimeout;
const appCode = fs.readFileSync(process.argv[2], "utf8");
const chatCode = fs.readFileSync(process.argv[3], "utf8");
const agentCode = fs.readFileSync(process.argv[4], "utf8");
const agentWebCode = fs.readFileSync(process.argv[5], "utf8");

function makeStorage() {
  const map = new Map();
  return {
    getItem(k) { return map.has(k) ? map.get(k) : null; },
    setItem(k, v) { map.set(String(k), String(v)); },
    removeItem(k) { map.delete(String(k)); },
    _keys() { return [...map.keys()]; }
  };
}

function makeFakeIndexedDB() {
  const stores = { chats: new Map(), presets: new Map() };
  function reqWrap(val) {
    const ls = {};
    const r = {
      result: val,
      addEventListener(ev, fn) { (ls[ev] = ls[ev] || []).push(fn); }
    };
    realSetTimeout(() => { for (const fn of (ls.success || [])) fn({ target: r }); }, 0);
    return r;
  }
  function txWrap(name) {
    const ls = {};
    const store = stores[name];
    const tx = {
      objectStore() {
        return {
          getAll() { return reqWrap([...store.values()]); },
          get(k) { return reqWrap(store.has(k) ? store.get(k) : undefined); },
          put(v) { const k = name === "chats" ? v.id : v.key; store.set(k, v); return reqWrap(k); },
          delete(k) { store.delete(k); return reqWrap(undefined); },
          clear() { store.clear(); return reqWrap(undefined); }
        };
      },
      addEventListener(ev, fn) { (ls[ev] = ls[ev] || []).push(fn); }
    };
    realSetTimeout(() => { for (const fn of (ls.complete || [])) fn({ target: tx }); }, 1);
    return tx;
  }
  const db = {
    objectStoreNames: { contains(n) { return Object.prototype.hasOwnProperty.call(stores, n); } },
    createObjectStore(n) { if (!stores[n]) stores[n] = new Map(); },
    transaction(n) { return txWrap(n); }
  };
  return {
    _stores: stores,
    open() {
      const ls = {};
      const r = { result: db, addEventListener(ev, fn) { (ls[ev] = ls[ev] || []).push(fn); } };
      realSetTimeout(() => {
        for (const fn of (ls.upgradeneeded || [])) fn({ target: r });
        for (const fn of (ls.success || [])) fn({ target: r });
      }, 0);
      return r;
    }
  };
}

class FakeNode {
  constructor(tag) {
    this.tagName = String(tag || "").toUpperCase();
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.style = {};
    this.className = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.parentNode = null;
    this._text = "";
    this.focused = false;
  }
  get firstChild() { return this.children[0] || null; }
  get nextSibling() {
    if (!this.parentNode) return null;
    const i = this.parentNode.children.indexOf(this);
    return i >= 0 && i + 1 < this.parentNode.children.length ? this.parentNode.children[i + 1] : null;
  }
  get textContent() {
    if (this.tagName === "#TEXT") return this._text;
    if (this.children.length === 0) return this._text;
    return this.children.map(c => c.textContent).join("");
  }
  set textContent(v) {
    this.children = [];
    this._text = String(v == null ? "" : v);
  }
  get nodeValue() { return this._text; }
  set nodeValue(v) { this._text = String(v == null ? "" : v); }
  appendChild(c) {
    if (c.tagName === "#FRAG") {
      for (const ch of c.children.slice()) this.appendChild(ch);
      c.children = [];
      return c;
    }
    if (c.parentNode) c.parentNode.removeChild(c);
    c.parentNode = this;
    this.children.push(c);
    if (this.tagName === "SELECT" && c.tagName === "OPTION" && !this.value) this.value = c.value || c.textContent;
    return c;
  }
  insertBefore(c, ref) {
    if (!ref) return this.appendChild(c);
    const i = this.children.indexOf(ref);
    if (i < 0) return this.appendChild(c);
    if (c.parentNode) c.parentNode.removeChild(c);
    c.parentNode = this;
    this.children.splice(i, 0, c);
    return c;
  }
  removeChild(c) {
    const i = this.children.indexOf(c);
    if (i >= 0) { this.children.splice(i, 1); c.parentNode = null; }
    return c;
  }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
    if (k === "value") this.value = String(v);
  }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  removeAttribute(k) { delete this.attrs[k]; }
  hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k); }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  dispatch(ev, obj) {
    for (const fn of (this.listeners[ev] || [])) fn(Object.assign({ currentTarget: this, target: this, preventDefault() {}, stopPropagation() {} }, obj));
  }
  click() { this.dispatch("click", {}); }
  focus() { this.focused = true; }
  findAll(pred, out) {
    out = out || [];
    if (pred(this)) out.push(this);
    for (const c of this.children) c.findAll(pred, out);
    return out;
  }
}

const ids = [
  "health-dot", "health-text", "theme-toggle", "lock-btn", "auth-gate", "key-input", "connect-btn", "gate-msg",
  "copy-key-cmd", "app", "tab-chat", "tab-status", "tab-metrics", "tab-setup", "tab-models", "tab-bench",
  "panel-chat", "panel-status", "panel-metrics", "panel-setup", "panel-models", "panel-bench",
  "chat-shell", "chat-sidebar", "new-chat-btn", "chat-storage-badge", "chat-search-input", "chat-search-clear",
  "chat-list", "import-chat-btn", "import-chat-input", "export-all-btn", "clear-history-btn",
  "sidebar-toggle-btn", "chat-title-text", "ctx-meter", "ctx-meter-label", "ctx-meter-bar", "ctx-meter-fill",
  "chat-settings-btn", "export-md-btn", "export-json-btn", "chat-settings-panel", "preset-select",
  "save-preset-btn", "reset-preset-btn", "delete-preset-btn", "preset-save-row", "preset-name-input",
  "preset-save-confirm", "preset-save-cancel", "system-prompt-input", "param-temperature", "param-top-p",
  "param-max-tokens", "chat-log", "chat-composer", "composer-drop-hint", "model-select", "effort-select",
  "attach-file-btn", "file-input", "attach-btn", "image-input", "vision-note", "attach-preview",
  "agent-composer-slot", "prompt-input", "send-btn", "stop-btn", "composer-hint", "enter-send-chk", "chat-msg",
  "img-lightbox", "lightbox-img", "lightbox-caption", "lightbox-close",
  "summary-cards", "status-msg", "copy-cards", "gpu-cards",
  "mx-view-live", "mx-view-hour", "mx-dl-csv", "mx-dl-json", "mx-tiles", "mx-msg", "mx-charts", "mx-cards",
  "setup-meta", "setup-snippets", "hw-banner", "model-pills", "models-msg", "model-grid", "models-refresh",
  "models-stamp", "model-list-wrap", "bench-start", "bench-stop", "bench-refresh", "bench-msg", "bench-log",
  "bench-results"
];
const elems = {};
for (const id of ids) {
  const tag = id.endsWith("-select") ? "SELECT" : (id.endsWith("-chk") || id.endsWith("-input") ? "INPUT" : "DIV");
  elems[id] = new FakeNode(tag);
  elems[id].id = id;
}

const localStorage = makeStorage();
const sessionStorage = makeStorage();
const fakeIDB = makeFakeIndexedDB();
let nowMs = 1000;
const performance = { now: () => nowMs };

let fakeChatStream = null;
let lastChatReq = null;
let fakeModelsPayload = [{
  id: "qwen4-35b-a3b", owned_by: "xenithium", max_model_len: 262144,
  architecture: { input_modalities: ["text"] }
}];
let fakeStatusCode = 200;
let serverStorageMode = "disk";
const serverChats = new Map();
const serverMedia = new Map();
const mediaFetchLog = [];
let serverPresets = [];
let serverPresetsRev = 0;
let blobSeq = 0;
const createdBlobUrls = [];
const revokedBlobUrls = [];
const nodeCrypto = require("crypto");

function makeReader(chunks) {
  let idx = 0;
  return {
    read() {
      if (idx >= chunks.length) return Promise.resolve({ done: true, value: undefined });
      const item = chunks[idx++];
      if (item.advanceMs) nowMs += item.advanceMs;
      return Promise.resolve({ done: false, value: new TextEncoder().encode(item.text) });
    }
  };
}

function fetch(url, opts) {
  const method = (opts && opts.method) || "GET";
  if (url === "/health") return Promise.resolve({ ok: true, status: 200 });
  if (url === "/v1/models") {
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ data: fakeModelsPayload }) });
  }
  if (url === "/ui/api/status") {
    if (fakeStatusCode !== 200) return Promise.resolve({ ok: false, status: fakeStatusCode, text: () => Promise.resolve("") });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({
      schema_version: 1, mode: "single", credit: "B-Line, built on Niluthon's Xenithium",
      api_base_url: "http://127.0.0.1:8000/v1", key_file_path: "/home/u/.local/share/bline/api-key",
      waiting: 0, total_decode_tps: 0, copies: [], gpus: []
    }) });
  }
  if (url === "/ui/api/models") {
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({
      hardware: { cards: [], ram_available_gib: 64, ram_total_gib: 64, disk_free_gib: 200 },
      models: [{
        id: "nanbeige43-33b-int4", name: "Nanbeige4.3-33B INT4", tier: "upstream", install_mode: "upstream_download",
        fit: { status: "does-not-fit", reasons: ["no cards"] }, measured: false,
        measured_speeds: { note: "No measured speed is published for this checkpoint.", source: "checked" }
      }]
    }) });
  }
  if (url.startsWith("/ui/api/chats")) {
    if (serverStorageMode === "browser") {
      if (method === "GET" && (url === "/ui/api/chats" || url.startsWith("/ui/api/chats?"))) {
        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ schema_version: 1, storage: "browser", chats: [] }) });
      }
      return Promise.resolve({ ok: false, status: 403, json: () => Promise.resolve({ error: { message: "disabled" } }) });
    }
    if (url === "/ui/api/chats" || url.startsWith("/ui/api/chats?")) {
      if (method === "GET") {
        const qm = url.indexOf("?q=");
        const q = qm >= 0 ? decodeURIComponent(url.slice(qm + 3)).toLowerCase() : "";
        const list = [];
        for (const c of serverChats.values()) {
          const hay = (c.title + "\n" + c.system_prompt + "\n" + c.messages.map(m => m.content).join("\n")).toLowerCase();
          if (q && hay.indexOf(q) < 0) continue;
          list.push({ id: c.id, rev: c.rev, title: c.title, model: c.model, preset_id: c.preset_id,
                      updated_at: c.updated_at, message_count: c.messages.length, preview: "", match_snippet: q ? c.title : undefined });
        }
        list.sort((a, b) => b.updated_at - a.updated_at);
        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ schema_version: 1, storage: "disk", chats: list }) });
      }
      if (method === "POST") {
        const d = JSON.parse(opts.body);
        const id = d.id || ("c-" + String(serverChats.size + 1));
        const doc = Object.assign({ schema_version: 1, created_at: Date.now() / 1000, updated_at: Date.now() / 1000,
                                    preset_id: "default", system_prompt: "", params: {}, messages: [] }, d, { id, rev: 1 });
        serverChats.set(id, doc);
        return Promise.resolve({ ok: true, status: 201, json: () => Promise.resolve(JSON.parse(JSON.stringify(doc))) });
      }
      if (method === "DELETE") {
        serverChats.clear();
        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ deleted: 0 }) });
      }
    } else {
      const id = decodeURIComponent(url.slice("/ui/api/chats/".length));
      if (method === "GET") {
        const c = serverChats.get(id);
        return c ? Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(JSON.parse(JSON.stringify(c))) })
                 : Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({ error: { message: "nf" } }) });
      }
      if (method === "PUT") {
        const d = JSON.parse(opts.body);
        const prev = serverChats.get(id);
        const doc = Object.assign({}, prev || { id, created_at: Date.now() / 1000 }, d,
                                  { id, rev: (prev ? prev.rev : 0) + 1, updated_at: Date.now() / 1000 });
        serverChats.set(id, doc);
        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(JSON.parse(JSON.stringify(doc))) });
      }
      if (method === "DELETE") {
        serverChats.delete(id);
        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ deleted: true, id }) });
      }
    }
  }
  if (url === "/ui/api/media" || url.startsWith("/ui/api/media/")) {
    const auth = (opts && opts.headers && opts.headers.Authorization) || "";
    mediaFetchLog.push({ method, url, hasBearer: auth === "Bearer fake-key-123", keyInUrl: url.indexOf("fake-key-123") >= 0 });
    if (auth !== "Bearer fake-key-123") {
      return Promise.resolve({ ok: false, status: 401, json: () => Promise.resolve({ error: { message: "unauth" } }) });
    }
    if (serverStorageMode === "browser") {
      return Promise.resolve({ ok: false, status: 403, json: () => Promise.resolve({ error: { message: "disabled" } }) });
    }
    if (url === "/ui/api/media" && method === "POST") {
      const buf = Buffer.from(opts.body);
      const sha = nodeCrypto.createHash("sha256").update(buf).digest("hex");
      const mime = (opts.headers && opts.headers["Content-Type"]) || "image/png";
      const ext = mime === "image/jpeg" ? "jpg" : (mime === "image/webp" ? "webp" : "png");
      const mediaFile = sha + "." + ext;
      const dedup = serverMedia.has(mediaFile);
      serverMedia.set(mediaFile, { bytes: new Uint8Array(buf), mime });
      return Promise.resolve({
        ok: true, status: dedup ? 200 : 201,
        json: () => Promise.resolve({ schema_version: 1, media_file: mediaFile, sha256: sha, mime, size: buf.length, name: mediaFile, deduplicated: dedup })
      });
    }
    if (url.startsWith("/ui/api/media/") && method === "GET") {
      const name = url.slice("/ui/api/media/".length);
      const rec = serverMedia.get(name);
      if (!rec) return Promise.resolve({ ok: false, status: 404 });
      return Promise.resolve({
        ok: true, status: 200,
        headers: { get: (k) => k.toLowerCase() === "content-type" ? rec.mime : null },
        blob: () => Promise.resolve(new global.Blob([rec.bytes], { type: rec.mime })),
        arrayBuffer: () => Promise.resolve(rec.bytes.buffer.slice(rec.bytes.byteOffset, rec.bytes.byteOffset + rec.bytes.byteLength))
      });
    }
  }
  if (url === "/ui/api/presets") {
    if (method === "GET") {
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({
        schema_version: 1, storage: serverStorageMode, rev: serverPresetsRev,
        presets: serverStorageMode === "disk" ? serverPresets : []
      }) });
    }
    if (method === "PUT") {
      const d = JSON.parse(opts.body);
      serverPresets = d.presets || [];
      serverPresetsRev += 1;
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({
        schema_version: 1, storage: "disk", rev: serverPresetsRev, presets: serverPresets
      }) });
    }
  }
  if (url === "/v1/chat/completions") {
    lastChatReq = JSON.parse(opts.body);
    return Promise.resolve({ ok: true, status: 200, body: { getReader: () => makeReader(fakeChatStream) } });
  }
  /* The opt-in agent and SKILL.md routes stay OFF in this harness (403), so the page must fall
     back to plain chat with zero chips and zero agent tool cards. */
  if (url === "/ui/api/agent/config") {
    return Promise.resolve({ ok: false, status: 403, json: () => Promise.resolve({ error: { message: "agent disabled" } }) });
  }
  if (url === "/ui/api/skills" || url.startsWith("/ui/api/skills/")) {
    return Promise.resolve({ ok: false, status: 403, json: () => Promise.resolve({ error: { message: "skills disabled" } }) });
  }
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
}

const document = {
  readyState: "complete",
  hidden: false,
  documentElement: new FakeNode("HTML"),
  body: new FakeNode("BODY"),
  getElementById: (id) => elems[id] || null,
  createElement: (tag) => new FakeNode(tag),
  createElementNS: (ns, tag) => new FakeNode(tag),
  createTextNode: (t) => { const n = new FakeNode("#TEXT"); n._text = String(t); return n; },
  createDocumentFragment: () => new FakeNode("#FRAG"),
  addEventListener() {}
};
const window = {
  document,
  addEventListener() {},
  matchMedia: () => ({ matches: false }),
  fetch: (u, o) => fetch(u, o),
  BLine: null,
  BLineCore: null
};
global.window = window;
global.document = document;
global.localStorage = localStorage;
global.sessionStorage = sessionStorage;
global.indexedDB = fakeIDB;
global.performance = performance;
global.fetch = fetch;
global.navigator = {};
global.AbortController = class { constructor() { this.signal = {}; } abort() {} };
global.TextDecoder = TextDecoder;
global.Blob = class { constructor(parts, opts) { this.parts = parts; this.type = (opts && opts.type) || ""; } };
global.URL = {
  createObjectURL: () => { const u = "blob:fake-" + String(++blobSeq); createdBlobUrls.push(u); return u; },
  revokeObjectURL: (u) => { revokedBlobUrls.push(u); }
};
global.setInterval = () => 0;
global.setTimeout = (fn) => { return 0; };
global.clearTimeout = () => {};

eval(appCode);
eval(agentCode);
eval(agentWebCode);
eval(chatCode);

async function run() {
  const B = window.BLine;
  const out = {};

  // 1. Unlock with Qwen4 (disk mode)
  B.verifyAndUnlock("fake-key-123");
  await new Promise(r => realSetTimeout(r, 40));
  out.q4_efforts = elems["effort-select"].children.map(o => o.value);
  out.q4_default = elems["effort-select"].value;
  out.q4_vision_disabled = elems["attach-btn"].disabled === true && !elems["attach-btn"].hasAttribute("hidden");
  out.q4_vision_note_visible = !elems["vision-note"].hasAttribute("hidden");
  out.storage_disk = B.chatState.storageMode;
  out.max_model_len = B.maxModelLenForModel("qwen4-35b-a3b");

  // 2. Payload checks for off & xhigh on Qwen4
  elems["effort-select"].value = "off";
  out.q4_body_off = B.buildChatBody("qwen4-35b-a3b", [{ role: "user", content: "hi" }]);
  elems["effort-select"].value = "xhigh";
  out.q4_body_xhigh = B.buildChatBody("qwen4-35b-a3b", [{ role: "user", content: "hi" }]);

  // 3. Per-model effort levels
  out.q38_spec = B.effortsForModel({ id: "qwen38-flash-next" });
  out.nb_spec = B.effortsForModel({ id: "nanbeige43-33b-int4" });
  out.nb_body_on = (() => { elems["effort-select"].value = "on"; return B.buildChatBody("nanbeige43-33b-int4", []); })();
  out.nb_body_off = (() => { elems["effort-select"].value = "off"; return B.buildChatBody("nanbeige43-33b-int4", []); })();
  out.srv_spec = B.effortsForModel({ id: "custom-alias", reasoning_efforts: ["off", "low", "high", "xhigh"], default_reasoning_effort: "high" });
  out.srv_toggle_spec = B.effortsForModel({ id: "custom-no-effort", reasoning_efforts: [] });
  out.vision_true = B.modelSupportsVision({ id: "v", architecture: { input_modalities: ["text", "image"] } });
  out.vision_false = B.modelSupportsVision({ id: "t", architecture: { input_modalities: ["text"] } });

  // 4. Preset + system prompt + sampling controls + sticky_key order
  B.applyPreset("coding");
  elems["param-max-tokens"].value = "1024";
  const bodyWithPreset = B.buildChatBody("qwen4-35b-a3b", [{ role: "user", content: "Write sort" }]);
  out.preset_sys_first = bodyWithPreset.messages[0].role === "system" && bodyWithPreset.messages[0].content.indexOf("software engineer") >= 0
    && bodyWithPreset.messages[1].role === "user" && bodyWithPreset.messages[1].content === "Write sort";
  out.preset_sampling = { temperature: bodyWithPreset.temperature, top_p: bodyWithPreset.top_p, max_tokens: bodyWithPreset.max_tokens };

  // Save custom preset & delete custom preset
  const customP = await B.saveCustomPreset("My Custom");
  out.custom_preset_saved = !!customP && serverPresets.length === 1 && serverPresets[0].name === "My Custom";
  const builtinDel = await B.deleteCustomPreset("coding");
  out.builtin_protected = builtinDel === false;
  const customDel = await B.deleteCustomPreset(customP.id);
  out.custom_preset_deleted = customDel === true && serverPresets.length === 0;
  B.applyPreset("default");

  // 5. Non-thinking reply: hidden <details>, Markdown (bold, code, table, safe link, blocked js: link, 0 XSS imgs), decode tok/s, context meter
  elems["effort-select"].value = "off";
  elems["prompt-input"].value = "Hello plain";
  nowMs = 10000;
  fakeChatStream = [
    { advanceMs: 2000, text: 'data: {"choices":[{"delta":{"content":"**Hi** [safe](https://example.com) [bad](javascript:alert(1)) <img src=x onerror=alert(1)>\\n\\n| A | B |\\n| --- | --- |\\n| 1 | 2 |\\n\\n```python\\nprint(1)\\n```"}}]}\n\n' },
    { advanceMs: 500, text: 'data: {"choices":[],"usage":{"prompt_tokens":32,"completion_tokens":50}}\n\ndata: [DONE]\n\n' }
  ];
  B.sendChat();
  await new Promise(r => realSetTimeout(r, 40));
  const arts = elems["chat-log"].findAll(n => n.className === "msg assistant");
  const lastA = arts[arts.length - 1];
  const det = lastA.findAll(n => n.tagName === "DETAILS")[0];
  const links = lastA.findAll(n => n.tagName === "A");
  const tables = lastA.findAll(n => n.tagName === "TABLE");
  out.non_think_hidden = det.hasAttribute("hidden");
  out.xss_imgs = lastA.findAll(n => n.tagName === "IMG").length;
  out.md_bold = lastA.findAll(n => n.tagName === "STRONG").length === 1;
  out.md_code_block = lastA.findAll(n => n.className === "md-code").length === 1;
  out.md_safe_links = links.length === 1 && links[0].getAttribute("href") === "https://example.com" && links[0].getAttribute("rel") === "noopener noreferrer";
  out.md_table = tables.length === 1;
  out.non_think_stats = lastA.findAll(n => n.className === "turn-stats")[0].textContent;
  out.ctx_meter_text = elems["ctx-meter-label"].textContent;

  // 6. Thinking reply: <details> visible, thinking-only duration
  elems["effort-select"].value = "xhigh";
  elems["prompt-input"].value = "Think hard";
  nowMs = 20000;
  fakeChatStream = [
    { advanceMs: 200, text: 'data: {"choices":[{"delta":{"reasoning":"step 1 "}}]}\n\n' },
    { advanceMs: 1000, text: 'data: {"choices":[{"delta":{"reasoning":"step 2"}}]}\n\n' },
    { advanceMs: 300, text: 'data: {"choices":[{"delta":{"content":"Answer 42"}}]}\n\n' },
    { advanceMs: 3000, text: 'data: {"choices":[],"usage":{"prompt_tokens":20,"completion_tokens":60}}\n\ndata: [DONE]\n\n' }
  ];
  B.sendChat();
  await new Promise(r => realSetTimeout(r, 40));
  const arts2 = elems["chat-log"].findAll(n => n.className === "msg assistant");
  const thinkA = arts2[arts2.length - 1];
  const det2 = thinkA.findAll(n => n.tagName === "DETAILS")[0];
  out.think_visible = !det2.hasAttribute("hidden");
  out.think_summary = thinkA.findAll(n => n.tagName === "SUMMARY")[0].textContent;

  // 7. Sidebar rename, search, export/import scrubbing, delete, clear
  const cid1 = B.chatState.activeChat.id;
  await B.renameChat(cid1, "Renamed Chat");
  out.renamed_ok = B.chatState.activeChat.title === "Renamed Chat" && elems["chat-title-text"].textContent === "Renamed Chat";

  const mdExport = B.exportChatMarkdown({
    title: "Test", model: "qwen4", system_prompt: "Key fake-key-123",
    messages: [{ role: "user", content: "Check /home/alice/x with Bearer secret_token_12345 and sk_live_abcdef123456" }]
  });
  const jsonExport = B.exportChatsJson([B.chatState.activeChat]);
  out.export_scrubbed = mdExport.indexOf("fake-key-123") === -1 && mdExport.indexOf("/home/alice") === -1
    && mdExport.indexOf("secret_token_12345") === -1 && mdExport.indexOf("sk_live_") === -1 && mdExport.indexOf("<path>") >= 0;

  // Import JSON roundtrip + prototype pollution resistance
  const importPayload = JSON.stringify({
    format: "bline-chat-export", schema_version: 1,
    chats: [{ title: "Imported One", "__proto__": { polluted: true }, messages: [{ role: "user", content: "hello import" }, { role: "assistant", content: "imported reply" }] }]
  });
  const imported = await B.importChatsFromText(importPayload);
  out.import_ok = imported.length === 1 && imported[0].title === "Imported One" && ({}).polluted === undefined;

  // Search sidebar
  await B.searchChats("imported");
  out.search_ok = B.chatState.chats.length === 1 && B.chatState.chats[0].title === "Imported One";
  await B.searchChats("");

  // New chat clears active history while preserving saved chats
  B.newChat();
  out.after_new_history_len = B.state.history.length;
  out.sidebar_count = B.chatState.chats.length;

  // Restore saved chat keeps non-thinking <details> hidden and thinking visible
  await B.selectSavedChat(cid1);
  const restoredAs = elems["chat-log"].findAll(n => n.className === "msg assistant");
  out.restored_turns = B.state.history.length;
  out.restored_non_think_hidden = restoredAs[0].findAll(n => n.tagName === "DETAILS")[0].hasAttribute("hidden");
  out.restored_think_visible = !restoredAs[1].findAll(n => n.tagName === "DETAILS")[0].hasAttribute("hidden");

  // Delete single chat
  await B.deleteChat(cid1);
  out.after_delete_count = B.chatState.chats.length;

  // Clear all chats
  await B.clearChatHistory();
  out.after_clear_count = B.chatState.chats.length;
  out.ls_keys = localStorage._keys();

  // 8. Non-loopback browser-only IndexedDB mode (zero API key in IDB or localStorage)
  B.lockDown();
  serverStorageMode = "browser";
  B.verifyAndUnlock("fake-key-123");
  await new Promise(r => realSetTimeout(r, 40));
  out.browser_mode = B.chatState.storageMode;
  elems["effort-select"].value = "off";
  elems["prompt-input"].value = "Team browser chat";
  fakeChatStream = [
    { advanceMs: 100, text: 'data: {"choices":[{"delta":{"content":"Browser reply"}}]}\n\n' },
    { advanceMs: 100, text: 'data: [DONE]\n\n' }
  ];
  B.sendChat();
  await new Promise(r => realSetTimeout(r, 50));
  const idbDump = JSON.stringify([...fakeIDB._stores.chats.values()]);
  out.idb_persisted = fakeIDB._stores.chats.size === 1 && idbDump.indexOf("Browser reply") >= 0 && idbDump.indexOf("fake-key-123") === -1;

  // 9. Setup snippets, Models tab, Status 500, Benchmark below, Ctrl+Enter hint
  const snReal = B.buildSetupSnippets("http://127.0.0.1:8000/v1", "/home/u/.local/share/bline/api-key", "qwen4-35b-a3b");
  const snPh = B.buildSetupSnippets("http://127.0.0.1:8000/v1", "<API_KEY_FROM_FILE>", "qwen4-35b-a3b");
  out.curl_real_clean = snReal[0].text.indexOf("<API_KEY_FROM_FILE>") === -1 && snReal[0].text.indexOf("key_file_path above") >= 0 && snReal[0].text.indexOf("below") === -1;
  out.curl_ph_above = snPh[0].text.indexOf("<API_KEY_FROM_FILE>") >= 0 && snPh[0].text.indexOf("key_file_path above") >= 0;
  out.py_above = snReal[1].text.indexOf("key_file_path above") >= 0 && snReal[1].text.indexOf("below") === -1;

  // c643 F18: 7 cards - the original 3 intact in order, then Codex CLI, OpenCode, Continue, Aider
  out.setup_snippet_count = snReal.length === 7 && snPh.length === 7;
  const snTitles = snReal.map(s => s.title);
  out.setup_order_intact = snTitles[0] === "curl (key read from the file by the shell)"
    && snTitles[1] === "Python client (key read from the file)"
    && snTitles[2] === "App settings card (no secret inside)";
  const codexCard = snReal[3], ocCard = snReal[4], contCard = snReal[5], aiderCard = snReal[6];
  out.codex_card = codexCard.title.indexOf("Codex CLI") >= 0 && codexCard.text.indexOf("~/.codex/config.toml") >= 0
    && codexCard.text.indexOf("[model_providers.bline]") >= 0
    && codexCard.text.indexOf("base_url = \"http://127.0.0.1:8000/v1\"") >= 0
    && codexCard.text.indexOf("env_key = \"BLINE_API_KEY\"") >= 0
    && codexCard.text.indexOf("wire_api = \"responses\"") >= 0
    && codexCard.text.indexOf("[profiles.bline]") >= 0
    && codexCard.text.indexOf("model = \"qwen4-35b-a3b\"") >= 0
    && codexCard.text.indexOf("BLINE_API_KEY=\"$(cat '/home/u/.local/share/bline/api-key')\" codex --profile bline") >= 0
    && codexCard.text.indexOf("Or run: scripts/bline-ctl.sh connect codex --write") >= 0;
  let ocJson = null;
  try {
    ocJson = JSON.parse(ocCard.text.split("\n").filter(l => l.indexOf("//") !== 0).join("\n"));
  } catch (e) { ocJson = null; }
  out.opencode_card = ocCard.title.indexOf("OpenCode") >= 0
    && ocCard.text.indexOf("~/.config/opencode/opencode.json") >= 0
    && ocCard.text.indexOf("Or run: scripts/bline-ctl.sh connect opencode --write") >= 0
    && ocJson !== null && ocJson.provider && ocJson.provider.bline
    && ocJson.provider.bline.npm === "@ai-sdk/openai-compatible"
    && ocJson.provider.bline.options.baseURL === "http://127.0.0.1:8000/v1"
    && ocJson.provider.bline.options.apiKey === "{env:BLINE_API_KEY}"
    && ocJson.provider.bline.models["qwen4-35b-a3b"] !== undefined
    && ocJson.model === "bline/qwen4-35b-a3b";
  out.continue_card = contCard.title.indexOf("Continue") >= 0
    && contCard.text.indexOf("~/.continue/config.yaml") >= 0
    && contCard.text.indexOf("provider: openai") >= 0
    && contCard.text.indexOf("model: qwen4-35b-a3b") >= 0
    && contCard.text.indexOf("apiBase: http://127.0.0.1:8000/v1") >= 0
    && contCard.text.indexOf("apiKey: ${{ secrets.BLINE_API_KEY }}") >= 0
    && contCard.text.indexOf("- chat") >= 0 && contCard.text.indexOf("- edit") >= 0 && contCard.text.indexOf("- apply") >= 0
    && contCard.text.indexOf("Or run: scripts/bline-ctl.sh connect continue --write") >= 0;
  out.aider_card = aiderCard.title.indexOf("Aider") >= 0
    && aiderCard.text.indexOf("OPENAI_API_BASE=\"http://127.0.0.1:8000/v1\"") >= 0
    && aiderCard.text.indexOf("OPENAI_API_KEY=\"$(cat '/home/u/.local/share/bline/api-key')\"") >= 0
    && aiderCard.text.indexOf("aider --model openai/qwen4-35b-a3b") >= 0
    && aiderCard.text.indexOf("Or run: scripts/bline-ctl.sh connect aider --check") >= 0;
  const allCards = snReal.concat(snPh).map(s => s.text).join("\n");
  const cardsNoBase = allCards.split("http://127.0.0.1:8000/v1").join("");
  out.cards_no_external_urls = cardsNoBase.indexOf("http://") === -1 && cardsNoBase.indexOf("https://") === -1;
  out.cards_no_raw_key = allCards.indexOf("fake-key-123") === -1;
  out.ph_cards = snPh[3].text.indexOf("$(cat '<API_KEY_FROM_FILE>')") >= 0
    && snPh[4].text.indexOf("$(cat '<API_KEY_FROM_FILE>')") >= 0
    && snPh[5].text.indexOf("$(cat '<API_KEY_FROM_FILE>')") >= 0
    && snPh[6].text.indexOf("$(cat '<API_KEY_FROM_FILE>')") >= 0;
  const modelText = elems["model-grid"].textContent;
  out.models_no_measured_note = modelText.indexOf("measured note:") === -1 && modelText.indexOf("No measured speed") >= 0;
  fakeStatusCode = 500;
  B.checkStatusOnce();
  await new Promise(r => realSetTimeout(r, 20));
  out.status_err_clean = elems["status-msg"].textContent.indexOf("later subtask") === -1 && elems["status-msg"].textContent.indexOf("HTTP 500") >= 0;
  B.renderBench({ state: "failed", exit_code: 2, available: true, log: ["err line"] });
  out.bench_below = elems["bench-msg"].textContent.indexOf("below") >= 0 && elems["bench-msg"].textContent.indexOf("above") === -1;
  out.hint_default = elems["composer-hint"].textContent;
  elems["enter-send-chk"].checked = true;
  elems["enter-send-chk"].dispatch("change", {});
  out.hint_enter = elems["composer-hint"].textContent;

  // 10. Task 2: Vision modality detection, magic-byte checks, UTF-8 text files, SHA-256 cache, data: URI forwarding, blob URL revocation
  const pngBytes = new Uint8Array([
    0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a,
    0x00, 0x00, 0x00, 0x0d, 0x49, 0x48, 0x44, 0x52,
    0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01,
    0x08, 0x02, 0x00, 0x00, 0x00, 0x90, 0x77, 0x53, 0xde
  ]);
  const jpgBytes = new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 0x4a, 0x46, 0x49, 0x46, 0x00, 0x01, 0xff, 0xd9]);
  const webpBytes = new Uint8Array([0x52, 0x49, 0x46, 0x46, 0x1a, 0x00, 0x00, 0x00, 0x57, 0x45, 0x42, 0x50, 0x56, 0x50, 0x38, 0x4c, 0x00, 0x00]);
  const svgBytes = new TextEncoder().encode('<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>');
  const gifBytes = new TextEncoder().encode("GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00");

  // Re-unlock in disk mode with a text-only model + a vision model
  B.lockDown();
  serverStorageMode = "disk";
  serverChats.clear();
  serverMedia.clear();
  mediaFetchLog.length = 0;
  createdBlobUrls.length = 0;
  revokedBlobUrls.length = 0;
  fakeModelsPayload = [
    { id: "text-only", owned_by: "xenithium", max_model_len: 131072, architecture: { input_modalities: ["text"] } },
    { id: "vision-model", owned_by: "xenithium", max_model_len: 262144, architecture: { input_modalities: ["text", "image"] } }
  ];
  B.verifyAndUnlock("fake-key-123");
  await new Promise(r => realSetTimeout(r, 40));

  // On text-only model: image attach is refused with XEN_VISION=1, while UTF-8 text files work
  const imgOffRes = B.addPendingImageBytes(pngBytes, "shot.png", "image/png");
  const binRes = B.addPendingTextBytes(new Uint8Array([0x41, 0x00, 0x42]), "bin.dat", "application/octet-stream");
  const badUtf8Res = B.addPendingTextBytes(new Uint8Array([0xff, 0xfe, 0xfd]), "bad.txt", "text/plain");
  const bigTxtRes = B.addPendingTextBytes(new Uint8Array(512 * 1024 + 1).fill(65), "huge.txt", "text/plain");
  const okTxtRes = B.addPendingTextBytes(new TextEncoder().encode("def hi():\n    return '<script>x</script> /home/alice/k fake-key-123'\n"), "/home/alice/app.py", "text/x-python");
  out.text_file_guards = !imgOffRes.ok && imgOffRes.error.indexOf("XEN_VISION=1") >= 0
    && !binRes.ok && !badUtf8Res.ok && !bigTxtRes.ok
    && okTxtRes.ok && okTxtRes.item.name === "app.py" && okTxtRes.item.lines === 3;

  // Switch to vision-model: attach-btn enabled, vision-note hidden
  elems["model-select"].value = "vision-model";
  elems["model-select"].dispatch("change", {});
  out.vision_on_ui = elems["attach-btn"].disabled === false && elems["vision-note"].hasAttribute("hidden");

  // Magic-byte sniffing & limits (SVG/GIF/>6 MiB/>4 images rejected; PNG/JPEG/WebP accepted)
  const svgRej = B.addPendingImageBytes(svgBytes, "evil.svg", "image/png");
  const gifRej = B.addPendingImageBytes(gifBytes, "anim.gif", "image/gif");
  const bigImgRej = B.addPendingImageBytes(new Uint8Array(6 * 1024 * 1024 + 1), "big.png", "image/png");
  const p1 = B.addPendingImageBytes(pngBytes, "one.png", "image/png");
  const p2 = B.addPendingImageBytes(jpgBytes, "two.jpg", "image/jpeg");
  const p3 = B.addPendingImageBytes(webpBytes, "three.webp", "image/webp");
  const p4 = B.addPendingImageBytes(pngBytes, "four.png", "image/png");
  const p5 = B.addPendingImageBytes(pngBytes, "five.png", "image/png");
  out.img_guards = !svgRej.ok && !gifRej.ok && !bigImgRej.ok
    && p1.ok && p2.ok && p3.ok && p4.ok && !p5.ok
    && B.chatState.pendingImages.length === 4;

  // Pure-JS sha256Hex matches Node crypto sha256 bit-for-bit
  const expectedPngSha = nodeCrypto.createHash("sha256").update(Buffer.from(pngBytes)).digest("hex");
  const gotJsSha = await B.sha256Hex(pngBytes);
  out.sha256_match = gotJsSha === expectedPngSha;

  // Trim to 2 images (PNG + WebP) + 1 text file (app.py) and send in disk mode
  B.removePendingAttachment("image", p4.item.id);
  B.removePendingAttachment("image", p2.item.id);
  elems["effort-select"].value = "off";
  elems["prompt-input"].value = "Check these attachments";
  fakeChatStream = [
    { advanceMs: 50, text: 'data: {"choices":[{"delta":{"content":"Looks good"}}]}\n\n' },
    { advanceMs: 50, text: 'data: [DONE]\n\n' }
  ];
  await B.sendChat();
  await new Promise(r => realSetTimeout(r, 40));

  const lastUserMsg = lastChatReq && lastChatReq.messages[lastChatReq.messages.length - 1];
  const savedVisionChat = [...serverChats.values()][0];
  const savedChatJson = JSON.stringify(savedVisionChat);
  const mdAttExport = B.exportChatMarkdown(savedVisionChat);
  const userArts = elems["chat-log"].findAll(n => n.className === "msg user");
  const fileDetails = userArts[0].findAll(n => n.className === "msg-file");
  out.disk_vision_send = Array.isArray(lastUserMsg.content)
    && lastUserMsg.content[0].type === "text" && lastUserMsg.content[0].text.indexOf("Attached file: app.py") >= 0
    && lastUserMsg.content[1].type === "image_url" && lastUserMsg.content[1].image_url.url.indexOf("data:image/png;base64,") === 0
    && lastUserMsg.content[2].type === "image_url" && lastUserMsg.content[2].image_url.url.indexOf("data:image/webp;base64,") === 0
    && savedChatJson.indexOf("data:image/") === -1
    && savedVisionChat.messages[0].attachments.length === 3
    && fileDetails.length === 1
    && userArts[0].findAll(n => n.tagName === "SCRIPT").length === 0
    && mdAttExport.indexOf("/home/alice") === -1 && mdAttExport.indexOf("fake-key-123") === -1
    && mdAttExport.indexOf("[Attached image: one.png") >= 0;

  // Reload saved vision chat: fetches /ui/api/media/<sha>.<ext> via Bearer into blob: URL, NEVER sets raw /ui/api/media in <img src>
  const mediaBeforeReload = mediaFetchLog.length;
  await B.selectSavedChat(savedVisionChat.id);
  await new Promise(r => realSetTimeout(r, 40));
  const reloadImgs = elems["chat-log"].findAll(n => n.className === "msg-img");
  const getLogs = mediaFetchLog.slice(mediaBeforeReload).filter(x => x.method === "GET");
  out.reload_bearer_blob = reloadImgs.length === 2
    && reloadImgs.every(im => (im.getAttribute("src") || "").indexOf("blob:") === 0)
    && getLogs.length === 2 && getLogs.every(x => x.hasBearer && !x.keyInUrl)
    && mediaFetchLog.every(x => x.hasBearer && !x.keyInUrl);

  // Follow-up turn on reloaded vision chat rehydrates prior image data: URIs when vision is ON,
  // and gracefully omits image_url parts (avoiding 400) when switched to text-only model
  const wireVis = await B.buildWireMessageFromDoc(savedVisionChat.messages[0], true);
  const wireTextOnly = await B.buildWireMessageFromDoc(savedVisionChat.messages[0], false);
  const badImp = B.parseImportJson(JSON.stringify({
    chats: [{ title: "Evil import", messages: [{ role: "user", content: "hi", attachments: [
      { kind: "image", name: "../../api-key", mime: "image/svg+xml", media_file: "../../api-key" }
    ] }] }]
  }));
  const badImpAtt = badImp[0].messages[0].attachments[0];
  out.rehydrate_and_import_safe = Array.isArray(wireVis.content)
    && wireVis.content.filter(p => p.type === "image_url").length === 2
    && typeof wireTextOnly.content === "string" && wireTextOnly.content.indexOf("omitted") >= 0
    && badImpAtt.media_file === undefined && badImpAtt.mime === undefined && badImpAtt.name === "api-key";

  // Lock revokes all created blob: URLs
  const createdBeforeLock = createdBlobUrls.slice();
  B.lockDown();
  const revokedSet = new Set(revokedBlobUrls);
  out.blobs_revoked_on_lock = createdBeforeLock.length > 0 && createdBeforeLock.every(u => revokedSet.has(u));

  // Non-loopback browser mode: stores images in IndexedDB "media" (zero server /ui/api/media requests, zero API key)
  serverStorageMode = "browser";
  mediaFetchLog.length = 0;
  B.verifyAndUnlock("fake-key-123");
  await new Promise(r => realSetTimeout(r, 40));
  elems["model-select"].value = "vision-model";
  elems["model-select"].dispatch("change", {});
  B.addPendingImageBytes(pngBytes, "lan.png", "image/png");
  elems["prompt-input"].value = "LAN vision";
  fakeChatStream = [
    { advanceMs: 50, text: 'data: {"choices":[{"delta":{"content":"LAN ok"}}]}\n\n' },
    { advanceMs: 50, text: 'data: [DONE]\n\n' }
  ];
  await B.sendChat();
  await new Promise(r => realSetTimeout(r, 40));
  const idbMediaDump = JSON.stringify([...fakeIDB._stores.media.values()]);
  out.browser_vision_idb = mediaFetchLog.length === 0
    && fakeIDB._stores.media.size >= 1
    && idbMediaDump.indexOf("fake-key-123") === -1
    && Array.isArray(lastChatReq.messages[lastChatReq.messages.length - 1].content)
    && lastChatReq.messages[lastChatReq.messages.length - 1].content[1].image_url.url.indexOf("data:image/png;base64,") === 0;

  /* The opt-in agent + SKILL.md assets are loaded next (403 above), so the page must stay plain chat. */
  const agState = B.agentState ? B.agentState() : null;
  const skState = B.skillsState ? B.skillsState() : null;
  out.agent_js_loaded = !!(window.BLineAgent && typeof window.BLineAgent.create === "function");
  out.agent_web_js_loaded = !!(window.BLineAgentWeb && typeof window.BLineAgentWeb.create === "function");
  out.agent_api_exposed = !!(B.agentState && B.skillsState && B.setAgentMode && B.refreshAgentConfig
                             && B.decideAgentApproval && B.stopAgentTurn && B.refreshSkills);
  out.agent_stays_off = !!(agState && agState.enabled === false && agState.mode === "chat");
  out.skills_stay_off = !!(skState && skState.enabled === false && Object.keys(skState.selected).length === 0);

  console.log(JSON.stringify(out));
}
run().catch(e => { console.error(e); process.exit(1); });
"""
    harness_path = os.path.join(work, "ui_harness.js")
    open(harness_path, "w", encoding="utf-8").write(harness)
    r = subprocess.run(["node", harness_path, APP_JS, CHAT_JS, AGENT_JS, AGENT_WEB_JS],
                       capture_output=True, text=True, timeout=30)
    check(S, "node DOM harness ran cleanly", r.returncode == 0, r.stderr[-400:])
    if r.returncode != 0:
        return
    d = json.loads(r.stdout)
    check(S, "node DOM harness loads agent.js + agent-web.js and the chat API exposes every agent/skill control",
          d["agent_js_loaded"] is True and d["agent_web_js_loaded"] is True and d["agent_api_exposed"] is True,
          (d["agent_js_loaded"], d["agent_web_js_loaded"], d["agent_api_exposed"]))
    check(S, "with /ui/api/agent/config and /ui/api/skills at 403 the page stays plain chat (no tools, no chips)",
          d["agent_stays_off"] is True and d["skills_stay_off"] is True,
          (d["agent_stays_off"], d["skills_stay_off"]))
    check(S, "Qwen4 dropdown shows only real levels [off, low, high, xhigh], default high; disk mode detected",
          d["q4_efforts"] == ["off", "low", "high", "xhigh"] and d["q4_default"] == "high"
          and d["storage_disk"] == "disk" and d["max_model_len"] == 262144, d["q4_efforts"])
    check(S, "Qwen4 off / xhigh chat payloads match template",
          d["q4_body_off"]["enable_thinking"] is False and d["q4_body_off"]["reasoning_effort"] == "off"
          and d["q4_body_xhigh"]["enable_thinking"] is True and d["q4_body_xhigh"]["reasoning_effort"] == "xhigh",
          (d["q4_body_off"], d["q4_body_xhigh"]))
    check(S, "Qwen3.8 / Nanbeige / server-declared effort levels match real model capabilities",
          d["q38_spec"]["levels"] == ["off", "low", "medium", "xhigh"] and d["q38_spec"]["def"] == "xhigh"
          and d["nb_spec"]["levels"] == ["off", "on"] and d["nb_body_on"]["enable_thinking"] is True
          and "reasoning_effort" not in d["nb_body_on"] and d["nb_body_off"]["enable_thinking"] is False
          and "reasoning_effort" not in d["nb_body_off"]
          and d["srv_spec"]["levels"] == ["off", "low", "high", "xhigh"]
          and d["srv_toggle_spec"]["mode"] == "toggle",
          (d["q38_spec"], d["nb_spec"], d["srv_spec"], d["srv_toggle_spec"]))
    check(S, "vision attach disabled with XEN_VISION=1 note on text-only model, enabled when image modality is declared",
          d["q4_vision_disabled"] is True and d["q4_vision_note_visible"] is True
          and d["vision_true"] is True and d["vision_false"] is False
          and d["vision_on_ui"] is True,
          (d["q4_vision_disabled"], d["q4_vision_note_visible"], d["vision_on_ui"]))
    check(S, "presets & sampling: system prompt prepended before first user (sticky_key), temp/top_p/max_tokens sent",
          d["preset_sys_first"] is True and d["preset_sampling"] == {"temperature": 0.2, "top_p": 0.9, "max_tokens": 1024},
          d["preset_sampling"])
    check(S, "custom preset save/delete works and built-in presets are protected",
          d["custom_preset_saved"] is True and d["builtin_protected"] is True and d["custom_preset_deleted"] is True)
    check(S, "non-thinking reply hides <details class='reasoning'> (no empty Thought for box)",
          d["non_think_hidden"] is True, d["non_think_hidden"])
    check(S, "Markdown renders bold, code block, table, safe https link; blocks javascript: link and XSS <img>",
          d["md_bold"] is True and d["md_code_block"] is True and d["md_table"] is True
          and d["md_safe_links"] is True and d["xss_imgs"] == 0,
          (d["md_bold"], d["md_code_block"], d["md_table"], d["md_safe_links"], d["xss_imgs"]))
    check(S, "decode tok/s computed from first token time (100.0 tok/s) and context meter shows max_model_len",
          "100.0 tok/s" in d["non_think_stats"] and "TTFT 2.00s" in d["non_think_stats"]
          and "82 / 262,144" in d["ctx_meter_text"], (d["non_think_stats"], d["ctx_meter_text"]))
    check(S, "thinking reply shows <details> with thinking-only duration (1.3s, not 4.5s total)",
          d["think_visible"] is True and d["think_summary"] == "Thought for 1.3s", (d["think_visible"], d["think_summary"]))
    check(S, "sidebar rename, search, export scrubbing, and prototype-safe JSON import work",
          d["renamed_ok"] is True and d["export_scrubbed"] is True and d["import_ok"] is True and d["search_ok"] is True,
          (d["renamed_ok"], d["export_scrubbed"], d["import_ok"], d["search_ok"]))
    check(S, "New chat clears state.history while keeping saved chats in sidebar",
          d["after_new_history_len"] == 0 and d["sidebar_count"] == 2,
          (d["after_new_history_len"], d["sidebar_count"]))
    check(S, "restored saved chat restores turns and keeps non-thinking <details> hidden",
          d["restored_turns"] == 4 and d["restored_non_think_hidden"] is True and d["restored_think_visible"] is True,
          (d["restored_turns"], d["restored_non_think_hidden"], d["restored_think_visible"]))
    check(S, "single delete and Clear all remove chats; localStorage holds zero API key or chat data",
          d["after_delete_count"] == 1 and d["after_clear_count"] == 0 and set(d["ls_keys"]) <= {"bline_theme"},
          (d["after_delete_count"], d["after_clear_count"], d["ls_keys"]))
    check(S, "non-loopback browser mode persists to IndexedDB and never stores API key",
          d["browser_mode"] == "browser" and d["idb_persisted"] is True,
          (d["browser_mode"], d["idb_persisted"]))
    check(S, "Setup snippets say 'key_file_path above' and drop <API_KEY_FROM_FILE> comment when real path is set",
          d["curl_real_clean"] is True and d["curl_ph_above"] is True and d["py_above"] is True,
          (d["curl_real_clean"], d["curl_ph_above"], d["py_above"]))
    check(S, "c643 F18: buildSetupSnippets returns all 7 cards with the original 3 intact in order "
          "(curl, Python, App settings, then Codex CLI, OpenCode, Continue, Aider)",
          d["setup_snippet_count"] is True and d["setup_order_intact"] is True,
          (d["setup_snippet_count"], d["setup_order_intact"]))
    check(S, "c643 F18: Codex card carries [model_providers.bline] (base_url, env_key, wire_api=responses), "
          "[profiles.bline], the quoted key-path launch line and the bline-ctl.sh connect codex --write note",
          d["codex_card"] is True, d["codex_card"])
    check(S, "c643 F18: OpenCode card is parseable JSON with provider.bline (openai-compatible npm, baseURL, "
          "{env:BLINE_API_KEY}, per-model entry) and the bline-ctl.sh connect opencode --write note",
          d["opencode_card"] is True, d["opencode_card"])
    check(S, "c643 F18: Continue card carries provider openai, model, apiBase, ${{ secrets.BLINE_API_KEY }} and "
          "chat/edit/apply roles with the bline-ctl.sh connect continue --write note",
          d["continue_card"] is True, d["continue_card"])
    check(S, "c643 F18: Aider card launches via OPENAI_API_BASE + quoted key-file OPENAI_API_KEY with "
          "aider --model openai/<model> and the bline-ctl.sh connect aider --check note",
          d["aider_card"] is True, d["aider_card"])
    check(S, "c643 F18: all cards (real + placeholder paths) carry zero external http(s) URLs beyond the injected "
          "loopback base, zero raw key, and the placeholder cards shell-quote <API_KEY_FROM_FILE>",
          d["cards_no_external_urls"] is True and d["cards_no_raw_key"] is True and d["ph_cards"] is True,
          (d["cards_no_external_urls"], d["cards_no_raw_key"], d["ph_cards"]))
    check(S, "Models tab renders unmeasured note without 'measured note:' prefix",
          d["models_no_measured_note"] is True)
    check(S, "Status error banner has no dev TODO text; Benchmark failure says 'below'",
          d["status_err_clean"] is True and d["bench_below"] is True)
    check(S, "Ctrl+Enter hint visible by default and updates when Enter sends is checked",
          "Ctrl+Enter" in d["hint_default"] and "Shift+Enter" in d["hint_enter"],
          (d["hint_default"], d["hint_enter"]))
    check(S, "UTF-8 text/code file attachments enforce <=512 KiB and reject binary/NUL/invalid UTF-8; vision off refuses images with XEN_VISION=1",
          d["text_file_guards"] is True, d["text_file_guards"])
    check(S, "image attachment guards accept PNG/JPEG/WebP up to 4/msg and reject SVG, GIF, >6 MiB, and 5th image",
          d["img_guards"] is True and d["sha256_match"] is True, (d["img_guards"], d["sha256_match"]))
    check(S, "disk vision send forwards data: URIs, stores only SHA-256 media_file in chat JSON, renders text file without XSS, scrubs export",
          d["disk_vision_send"] is True, d["disk_vision_send"])
    check(S, "saved vision chat fetches /ui/api/media/<sha>.<ext> via Bearer into blob: URL (zero key in URL) and revokes all blob: URLs on Lock",
          d["reload_bearer_blob"] is True and d["blobs_revoked_on_lock"] is True and d["rehydrate_and_import_safe"] is True,
          (d["reload_bearer_blob"], d["blobs_revoked_on_lock"], d["rehydrate_and_import_safe"]))
    check(S, "non-loopback browser mode stores images in IndexedDB media store (zero server media calls, zero API key in IDB)",
          d["browser_vision_idb"] is True, d["browser_vision_idb"])


def sec_itlres(work):
    """The 200k-gap ITL resolution test (tests/install/test-itl-resolution.py): old vs new kBoundsItl."""
    spec = importlib.util.spec_from_file_location("test_itl_resolution", os.path.join(HERE, "test-itl-resolution.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.run(check, work)


SEC_FUNS = {"lib": sec_lib, "chat": sec_chat, "router": sec_router, "single": sec_single, "backend": sec_backend,
            "auditor": sec_auditor, "bench": sec_bench, "metrics": sec_metrics, "latency": sec_latency,
            "ux": sec_ux, "itlres": sec_itlres, "c643": sec_c643}


def main():
    global KEYFILE
    ap = argparse.ArgumentParser(description="B-Line UX-2 offline UI tests")
    ap.add_argument("workdir", nargs="?", help="scratch directory (default: mkdtemp)")
    ap.add_argument("--section", action="append", choices=SECTIONS, help="run only this section (repeatable)")
    args = ap.parse_args()
    work = os.path.abspath(args.workdir or tempfile.mkdtemp(prefix="bline-test-ui-"))
    os.makedirs(work, exist_ok=True)
    KEYFILE = os.path.join(work, "key")
    with open(KEYFILE, "w") as f:
        f.write(KEY + "\n")
    sections = args.section or SECTIONS
    t0 = time.time()
    try:
        for name in sections:
            print("=== section %s ===" % name)
            mark = len(procs)
            try:
                SEC_FUNS[name](work)
            except Exception as exc:
                import traceback
                traceback.print_exc()
                check(name, "section ran without exception", False, repr(exc))
            finally:
                kill_mark(mark)
    finally:
        for p in procs:
            try:
                p.kill()
            except Exception:
                pass
    passed = sum(1 for _, ok in results if ok)
    failed = [n for n, ok in results if not ok]
    print("\n%d passed, %d failed in %.1fs" % (passed, len(failed), time.time() - t0))
    for n in failed:
        print("FAILED  " + n)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
