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
# Host-only (no GPU needed), stdlib-only, no real keys (fake constant only).
#   python3 -I tests/install/test-ui.py [WORKDIR] [--section NAME]...
import argparse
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
KEY = "bline-testkey-0123456789"          # fake constant, never a real key
SECTIONS = ["lib", "router", "single", "backend", "auditor", "bench", "metrics"]

_spec = importlib.util.spec_from_file_location("bline_ui_lib", os.path.join(SCRIPTS, "bline_ui_lib.py"))
LIB = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(LIB)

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
    check(S, "CSP exact string",
          LIB.CSP == "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                     "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
    check(S, "UI_SECURITY_HEADERS exact",
          LIB.UI_SECURITY_HEADERS == {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                      "Content-Security-Policy": LIB.CSP})
    check(S, "constants", LIB.WINDOW_S == 6.0 and LIB.GENERATION_METRIC == "vllm:generation_tokens_total")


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

    # --no-ui: /ui becomes a plain 404
    pc, _ = fake("gamma")
    err2 = os.path.join(work, "router2.err")
    rc, _ = start_router([pc], extra=["--sysfs", "", "--no-ui"], errpath=err2)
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
    # the one http string allowed is the SVG namespace NAME the charts pass to createElementNS (an identifier, never fetched)
    svg_ns = 'var SVG_NS = "http://www.w3.org/2000/svg";'
    check(S, "no external URLs (http/https); the SVG namespace name only in its one constant",
          not re.search(r"https?://", html.replace(svg_ns, "")) and html.count("http://www.w3.org/2000/svg") == 1)
    check(S, "no <script src=...>", not re.search(r"<script\b[^>]*\bsrc\s*=", html))
    check(S, "no <link href=...>", not re.search(r"<link[^>]*\bhref\s*=", html))
    # count tags outside comments: the JS documentation block quotes "<script src>" literally
    code = re.sub(r"/\*.*?\*/", " ", html, flags=re.S)
    code = re.sub(r"<!--.*?-->", " ", code, flags=re.S)
    check(S, "inline <script> tags present and balanced",
          len(re.findall(r"<script\b", code)) == len(re.findall(r"</script>", code)) >= 1)
    check(S, "style tags balanced", len(re.findall(r"<style\b", code)) == len(re.findall(r"</style>", code)))
    check(S, "no eval(", not re.search(r"\beval\s*\(", html))
    check(S, "no innerHTML assignment", not re.search(r"\binnerHTML\s*=(?!=)", html))
    check(S, "no document.write(", not re.search(r"\bdocument\.write\s*\(", html))
    check(S, "html well-formed enough", b"<html" in html_bytes.lower() and b"</html>" in html_bytes.lower())
    bad = [ln for ln in html.splitlines() if "localStorage" in ln and "bline_theme" not in ln]
    check(S, "every localStorage reference uses bline_theme", not bad, bad[:3])
    bad = [ln for ln in html.splitlines() if "sessionStorage" in ln and "bline_api_key" not in ln]
    check(S, "every sessionStorage reference uses bline_api_key", not bad, bad[:3])
    m = re.search(r'<meta\s+name="viewport"\s+content="([^"]*)"', html)
    check(S, "viewport meta present with width=device-width", m is not None and "width=device-width" in m.group(1), m)
    calls = re.findall(r"fetch\(\s*([A-Za-z_][\w.]*)", html)
    check(S, "every fetch() root is an END_* constant", len(calls) >= 4 and all(c.startswith("END_") for c in calls), calls)
    check(S, "fetch roots are exactly the seven END_* constants",
          set(calls) == {"END_MODELS", "END_CHAT", "END_STATUS", "END_HEALTH", "END_PICKER", "END_BENCH", "END_METRICS"},
          sorted(set(calls)))
    for const, val in (("END_MODELS", '"/v1/models"'), ("END_CHAT", '"/v1/chat/completions"'),
                       ("END_STATUS", '"/ui/api/status"'), ("END_PICKER", '"/ui/api/models"'),
                       ("END_HEALTH", '"/health"'), ("END_BENCH", '"/ui/api/bench"'), ("END_METRICS", '"/ui/api/metrics"')):
        check(S, "constant %s is root-relative %s" % (const, val),
              ("var %s = %s;" % (const, val)) in html)
    check(S, "credit footer present", "B-Line, built on Niluthon's Xenithium" in html)
    check(S, "shell never embeds the API key", KEY not in html)


    check(S, "Benchmark tab: a tab button and its panel, wired into TAB_IDS",
          'id="tab-bench"' in html and 'id="panel-bench"' in html and '"bench"]' in html)
    check(S, "Benchmark tab: the page can only POST start or stop (no suite, url or flag from the browser)",
          "action: action" in html and re.search(r"benchAction\(\"start\"\)", html) is not None
          and re.search(r"benchAction\(\"stop\"\)", html) is not None and "--suite" not in html)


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
    check(S, "GpuLive: info per card (bdf, cap 275 W, max clock 2800 MHz, VRAM total null without the root-only file)",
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
    check(S, "ring: payload keys", set(snap) == {"schema_version", "instance", "interval_s", "window_s", "capacity", "idle_stop_s",
                                                 "seq", "sampling", "cards", "samples"} and snap["schema_version"] == 1, sorted(snap))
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
    check(S, "page: a Metrics tab button and panel, wired into TAB_IDS",
          'id="tab-metrics"' in html and 'id="panel-metrics"' in html and '"metrics"' in re.search(r"var TAB_IDS = \[[^\]]*\]", html).group(0))
    check(S, "page: END_METRICS is root-relative and the only query it adds is ?since=<a number it computed>",
          'var END_METRICS = "/ui/api/metrics";' in html and html.count("fetch(END_METRICS") == 1
          and 'fetch(END_METRICS + ((mx.instance && mx.seq > 0) ? "?since=" + String(mx.seq) : ""),' in html
          and "mx.seq = Math.floor(s.seq)" in html)
    code = re.sub(r"<!--.*?-->", " ", re.sub(r"/\*.*?\*/", " ", html, flags=re.S), flags=re.S)   # outside comments
    check(S, "page: no HTML sink in the code (innerHTML, outerHTML, insertAdjacentHTML, DOMParser, srcdoc, createContextualFragment)",
          not re.search(r"\b(innerHTML|outerHTML|insertAdjacentHTML|DOMParser|srcdoc|createContextualFragment)\b", code))
    check(S, "page: no inline event handler attributes set from script", not re.search(r"setAttribute\(\s*[\"']on", html)
          and not re.search(r"\.on[a-z]+\s*=(?!=)", html))
    check(S, "page: SVG elements only through createElementNS(SVG_NS, ...), attributes from code, text via textContent",
          html.count("createElementNS(") == 1 and "document.createElementNS(SVG_NS, tag)" in html)
    mxjs = html[html.index("/* ------------------------------------- Metrics tab"):html.index("/* ---------------------------------- tabs & wiring")]
    literals = re.findall(r'"((?:[^"\\\n]|\\.)*)"', mxjs)
    check(S, "page: the Metrics code builds no markup: no string literal with a tag, text set with textContent / el()",
          not [x for x in literals if re.search(r"<[A-Za-z/!]", x)] and "textContent" in mxjs and "nodeValue" not in mxjs,
          [x for x in literals if re.search(r"<[A-Za-z/!]", x)][:3])
    check(S, "page: polling only while the panel is shown and the browser tab visible (document.hidden, selectTab, visibilitychange)",
          "return state.authed && !document.hidden && !!p && !p.hasAttribute(\"hidden\");" in html
          and 'if (name === "metrics") { mxStart(); } else { mxStop(); }' in html
          and "if (document.hidden) { stopPolling(); mxStop(); }" in html)
    check(S, "page: Lock forgets the charts (resetMetrics in lockDown)", re.search(r"function lockDown\(\) \{[^}]*resetMetrics\(\);", html) is not None)
    dark = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"]
    light = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
    slots_ok = all(("--mx-s%d: %s;" % (i + 1, dark[i])) in html for i in range(8)) and \
        all(html.count("--mx-s%d: %s;" % (i + 1, light[i])) == 2 for i in range(8))
    check(S, "page: the 8 validated series colours per theme in their fixed order (dark default, OS-light and toggle-light)", slots_ok)
    check(S, "page: series colours are used only for lines, dots and swatches, never for text",
          not re.search(r"\.mx-(tick|endval|note|reflabel|sub|legend|when)[^{]*\{[^}]*var\(--mx-s", html)
          and not re.search(r"(?<![-\w])color:\s*var\(--mx-s", html))
    check(S, "page: one y-axis per chart (a single Y scale function in the drawing code)", mxjs.count("function Y(") == 1)


SEC_FUNS = {"lib": sec_lib, "router": sec_router, "single": sec_single, "backend": sec_backend, "auditor": sec_auditor, "bench": sec_bench,
            "metrics": sec_metrics}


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
