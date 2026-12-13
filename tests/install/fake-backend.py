#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
# A stand-in for one B-Line server, for the install and router tests: /health, /metrics, /v1/models,
# /v1/chat/completions (JSON and SSE). A user message containing SLOW takes 1.5 s; DIE ends the process.
# Answers carry X-Backend: NAME.
# --served ID: as the real server, a request that names another model gets 404 (without it any name is taken).
# GET /metrics needs no key (as the real xenithium-server) and serves Prometheus text whose values advance
# with wall time, so any two scrapes show movement the UI can rate. A message containing "THINK" streams
# delta.reasoning chunks before delta.content; stream_options.include_usage adds a final usage chunk
# (choices: []) last before [DONE].
# --rich-metrics adds what the Metrics tab charts (waiting, drafter steps and accepted tokens, engine steps, the Tier-2
# spill counters, preemptions), all moving with wall time. GET /fake/scrapes (no key) = how many /metrics reads it served.
import argparse, base64, json, math, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, required=True)
ap.add_argument("--host", default="127.0.0.1")
ap.add_argument("--name", default="b")
ap.add_argument("--key-file")
ap.add_argument("--slow", type=float, default=1.5)
ap.add_argument("--served")
ap.add_argument("--rich-metrics", action="store_true")
ap.add_argument("--vision", action="store_true")
ap.add_argument("--script-mode", action="store_true")
a = ap.parse_args()
key = open(a.key_file).read().strip() if a.key_file else None

MODEL = a.served or "qwen4-35b-a3b"
T0 = time.monotonic()
mlock = threading.Lock()
mstate = {"gen": 0.0, "scrapes": 0, "last_chat": None}   # tokens streamed by finished chats; /metrics reads; last chat summary
sstate = {"turns": [], "idx": 0, "requests": []}   # scripted tool-call turns when --script-mode is on


# c590: the latency histograms, request-length histograms, prefix-cache, drafter and finish-reason series the Metrics tab's
# new charts read. Every counter grows linearly with elapsed time, so the percentiles of any window are constants the test
# knows exactly (tests/install/test-ui.py computes them independently from SHARES).
HIST_FAKE = {   # name: (bounds, share of the observations per bucket incl. +Inf, observations per second, mean value)
    "vllm:inter_token_latency_seconds": ([0.001, 0.005, 0.008, 0.01, 0.02, 0.1, 1.0], [0.0, 0.1, 0.4, 0.3, 0.15, 0.04, 0.01, 0.0], 800.0, 0.0105),
    "vllm:time_to_first_token_seconds": ([0.05, 0.1, 0.25, 0.5, 1.0, 2.5], [0.1, 0.3, 0.3, 0.2, 0.06, 0.03, 0.01], 2.0, 0.31),
    "vllm:e2e_request_latency_seconds": ([0.5, 1.0, 2.5, 5.0, 10.0, 30.0], [0.0, 0.1, 0.3, 0.3, 0.2, 0.09, 0.01], 2.0, 4.0),
    "vllm:request_queue_time_seconds": ([0.001, 0.01, 0.1, 1.0], [0.7, 0.1, 0.1, 0.09, 0.01], 2.0, 0.05),
    "vllm:request_prefill_time_seconds": ([0.05, 0.1, 0.25, 0.5, 1.0], [0.1, 0.3, 0.3, 0.2, 0.09, 0.01], 2.0, 0.27),
    "vllm:request_time_per_output_token_seconds": ([0.005, 0.01, 0.02, 0.05], [0.0, 0.5, 0.4, 0.09, 0.01], 2.0, 0.011),
    "vllm:request_prompt_tokens": ([100.0, 1000.0, 10000.0, 100000.0], [0.2, 0.5, 0.25, 0.05, 0.0], 2.0, 3000.0),
    "vllm:request_generation_tokens": ([10.0, 100.0, 1000.0, 10000.0], [0.05, 0.25, 0.5, 0.2, 0.0], 2.0, 900.0),
}


def rich_extra(out, el):
    for name, (bounds, shares, rate, mean) in HIST_FAKE.items():
        out.append("# HELP %s fake" % name)
        out.append("# TYPE %s histogram" % name)
        total = int(rate * el)
        cum = 0
        run = 0.0
        for i, le in enumerate(bounds + [None]):
            run += shares[i]
            cum = int(round(total * min(1.0, run)))
            out.append('%s_bucket{model_name="%s",le="%s"} %d' % (name, MODEL, "+Inf" if le is None else repr(le), cum if le is not None else total))
        out.append('%s_sum{model_name="%s"} %.17g' % (name, MODEL, total * mean))
        out.append('%s_count{model_name="%s"} %d' % (name, MODEL, total))

    def metric(name, mtype, help_, value):
        out.append("# HELP %s %s" % (name, help_))
        out.append("# TYPE %s %s" % (name, mtype))
        out.append('%s{model_name="%s"} %.17g' % (name, MODEL, value))

    metric("vllm:prompt_tokens_total", "counter", "Prefill tokens processed.", 1500.0 * el)
    metric("vllm:prefix_cache_queries_total", "counter", "Prompt tokens looked up.", 1000.0 * el)
    metric("vllm:prefix_cache_hits_total", "counter", "Prompt tokens from the prefix cache.", 600.0 * el)
    metric("vllm:spec_decode_num_draft_tokens_total", "counter", "Proposed draft tokens.", 300.0 * el)
    out.append("# HELP vllm:request_success_total Requests that ended, by finish reason.")
    out.append("# TYPE vllm:request_success_total counter")
    for reason, r in (("stop", 1.2), ("length", 0.6), ("cancelled", 0.0), ("error", 0.0), ("expired", 0.0)):
        out.append('vllm:request_success_total{model_name="%s",finished_reason="%s"} %.17g' % (MODEL, reason, r * el))


def metrics_text():
    # Simulated busy server: every value grows with elapsed monotonic time (the counter and the gauges
    # move between any two scrapes); HELP/TYPE lines and the {model_name="..."} label match the real one.
    el = time.monotonic() - T0
    with mlock:
        extra = mstate["gen"]
    gen = 4096.0 + 300.0 * el + extra
    pool = 1048576.0 + 4096.0 * el
    used = pool * (0.10 + 0.05 * (1.0 - math.exp(-el / 120.0)))
    running = 1.0 + 0.01 * el
    slots = 8.0 + 0.01 * el
    out = []

    def metric(name, mtype, help_, value):
        out.append("# HELP %s %s" % (name, help_))
        out.append("# TYPE %s %s" % (name, mtype))
        out.append('%s{model_name="%s"} %.17g' % (name, MODEL, value))

    metric("vllm:num_requests_running", "gauge", "Requests in decode.", running)
    metric("vllm:kv_cache_usage_perc", "gauge", "KV pool usage (1 = full).", used / pool)
    metric("xenithium:kv_pool_tokens", "gauge", "Tokens of KV in the shared pool.", pool)
    metric("xenithium:kv_used_tokens", "gauge", "Pool tokens held by running requests (and parked prefix-cache sequences).", used)
    metric("vllm:generation_tokens_total", "counter", "Tokens generated.", gen)
    metric("xenithium:request_slots", "gauge", "Requests the engine runs at once (0 = unlimited).", slots)
    if a.rich_metrics:   # 100 drafter steps/s with 200 accepted tokens/s = 3.0 tokens per step; 110 engine steps/s
        metric("vllm:num_requests_waiting", "gauge", "Requests waiting to be scheduled.", float(int(el) % 3))
        metric("vllm:spec_decode_num_drafts_total", "counter", "Speculative steps, one per request.", 100.0 * el)
        metric("vllm:spec_decode_num_accepted_tokens_total", "counter", "Accepted draft tokens.", 200.0 * el)
        metric("xenithium:engine_steps_total", "counter", "Engine steps.", 110.0 * el)
        metric("xenithium:kv_spill_saves_total", "counter", "Sequences the RAM tier gave up that went to NVMe (Tier-2 spill).", float(int(el / 2)))
        metric("xenithium:kv_spill_restores_total", "counter", "Requests continued from an NVMe record.", float(int(el / 3)))
        metric("xenithium:kv_spill_index_moved_total", "counter", "NVMe reloads whose record moved in the index.", float(int(el / 10)))
        metric("vllm:num_preemptions_total", "counter", "Requests preempted to free KV pages.", float(int(el / 5)))
    if a.rich_metrics:
        rich_extra(out, el)
    return ("\n".join(out) + "\n").encode()


# Failure hooks for the update tests (item 4): each names a file; while it exists, the matching
# response misbehaves. Checked per request, so a test can remove the file mid-run. Default: off.
def _hooked(name):
    p = os.environ.get(name)
    return bool(p) and os.path.exists(p)


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *x): pass

    def _ok(self):
        if key and self.headers.get("Authorization") != "Bearer " + key:
            b = b'{"error":"unauthorized"}'
            self.send_response(401); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
            return False
        return True

    def _json(self, obj, status=200):
        b = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json"); self.send_header("X-Backend", a.name)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_OPTIONS(self):   # as the real server: a CORS preflight is answered before the key check
        self.send_response(204); self.send_header("Content-Length", "0"); self.end_headers()

    def do_HEAD(self):
        b = json.dumps({"object": "list", "data": [{"id": "qwen4-35b-a3b"}]}).encode()
        if not self._ok(): return
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers()

    def do_GET(self):
        if self.path == "/health":
            return self._json({"ok": True})
        if self.path == "/fake/scrapes":   # test hook: the /metrics reads served so far
            with mlock:
                n = mstate["scrapes"]
            return self._json({"scrapes": n})
        if self.path == "/fake/last-chat":   # test hook: summary of last /v1/chat/completions payload (never keys)
            with mlock:
                last = mstate["last_chat"]
            return self._json({"last_chat": last})
        if a.script_mode and self.path == "/fake/requests":
            with mlock:
                reqs = list(sstate["requests"])
            return self._json({"requests": reqs})
        if self.path == "/metrics":   # no auth, like the real xenithium-server
            with mlock:
                mstate["scrapes"] += 1
            b = metrics_text()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("X-Backend", a.name)
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
            return
        modalities = ["text", "image"] if a.vision else ["text"]
        models = {"object": "list", "data": [{
            "id": a.served or "qwen4-35b-a3b",
            "object": "model",
            "owned_by": a.name,
            "architecture": {"input_modalities": modalities},
        }]}
        if self.path == "/v1/models" and _hooked("FAKE_NO_401"):
            return self._json(models)          # the hook: the key is not asked for
        if not self._ok(): return
        if self.path == "/v1/models":
            return self._json(models)
        self._json({"error": "nf"}, 404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        if a.script_mode and self.path == "/fake/script":
            d = json.loads(body or b"{}")
            with mlock:
                sstate["turns"] = list(d.get("turns") or [])
                sstate["idx"] = 0
                if d.get("reset_requests", True):
                    sstate["requests"] = []
            return self._json({"ok": True, "turns": len(sstate["turns"])})
        if not self._ok(): return
        d = json.loads(body or b"{}")
        if a.served and d.get("model") and d["model"] != a.served:
            return self._json({"error": {"message": "The model `%s` does not exist." % d["model"], "type": "NotFoundError"}}, 404)
        msgs = d.get("messages") if isinstance(d.get("messages"), list) else []
        image_urls = []
        text_parts = []
        for msg in msgs:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, str):
                text_parts.append(content)
            elif isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    ptype = part.get("type")
                    if ptype == "text" and isinstance(part.get("text"), str):
                        text_parts.append(part["text"])
                    elif ptype in ("image_url", "input_image") or (ptype is None and "image_url" in part):
                        iu = part.get("image_url")
                        url = iu if isinstance(iu, str) else (iu.get("url") if isinstance(iu, dict) else None)
                        if isinstance(url, str):
                            image_urls.append(url)
        if image_urls and not a.vision:
            return self._json({"error": {
                "message": "image input is off on this server: start it with --vision on (XEN_VISION=1) on a model with a vision tower",
                "type": "BadRequestError",
            }}, 400)
        image_mimes = []
        image_bytes = []
        for idx, url in enumerate(image_urls):
            if not url.startswith("data:image/") or ";base64," not in url:
                return self._json({"error": {
                    "message": "image %d: expected data:image/...;base64,... URI" % (idx + 1),
                    "type": "BadRequestError",
                }}, 400)
            head, b64 = url.split(";base64,", 1)
            mime = head[len("data:"):].strip().lower()
            try:
                raw_img = base64.b64decode(b64, validate=True)
            except Exception:
                return self._json({"error": {
                    "message": "image %d: invalid base64 image payload" % (idx + 1),
                    "type": "BadRequestError",
                }}, 400)
            image_mimes.append(mime)
            image_bytes.append(len(raw_img))
        with mlock:
            mstate["last_chat"] = {
                "messages_count": len(msgs),
                "text_len": sum(len(t) for t in text_parts),
                "image_count": len(image_urls),
                "image_mimes": image_mimes,
                "image_bytes": image_bytes,
                "all_data_uri": all(u.startswith("data:image/") for u in image_urls),
            }
        if a.script_mode:
            with mlock:
                sstate["requests"].append(d)
                turn = sstate["turns"][sstate["idx"]] if sstate["idx"] < len(sstate["turns"]) else {"content": "script-done"}
                sstate["idx"] += 1
            if turn.get("status") and int(turn["status"]) != 200:
                return self._json({"error": {"message": turn.get("error", "scripted error"), "type": "server_error"}}, int(turn["status"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream"); self.send_header("X-Backend", a.name)
            self.send_header("Transfer-Encoding", "chunked"); self.end_headers()
            def schunk(s):
                b = s.encode(); self.wfile.write(b"%x\r\n" % len(b) + b + b"\r\n"); self.wfile.flush()
            def semit(obj):
                schunk("data: " + json.dumps(obj) + "\n\n")
            delay = float(turn.get("delay_s", 0.0))
            rsn = turn.get("reasoning")
            if isinstance(rsn, str):
                rsn = [rsn]
            for part in (rsn or []):
                semit({"choices": [{"index": 0, "delta": {"reasoning": part}}], "backend": a.name})
                if delay > 0:
                    time.sleep(delay)
            cnt = turn.get("content")
            if isinstance(cnt, str):
                cnt = [cnt]
            for part in (cnt or []):
                semit({"choices": [{"index": 0, "delta": {"content": part}}], "backend": a.name})
                if delay > 0:
                    time.sleep(delay)
            if turn.get("echo_last_tool"):
                last_tool = ""
                for m in reversed(d.get("messages") or []):
                    if isinstance(m, dict) and m.get("role") == "tool":
                        last_tool = str(m.get("content") or "")
                        break
                semit({"choices": [{"index": 0, "delta": {"content": "TOOL_SAW:" + last_tool}}], "backend": a.name})
            tcs = turn.get("tool_calls") or []
            for idx, tc in enumerate(tcs):
                cid = str(tc.get("id") or ("chatcmpl-tool-%d-%d" % (sstate["idx"], idx)))
                name = str(tc.get("name") or "")
                raw_args = tc.get("arguments", "{}")
                if not isinstance(raw_args, str):
                    raw_args = json.dumps(raw_args)
                semit({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": idx, "id": cid, "type": "function",
                                                                          "function": {"name": name, "arguments": ""}}]}}], "backend": a.name})
                if delay > 0:
                    time.sleep(delay)
                if tc.get("chunk_args") and len(raw_args) > 2:
                    mid = len(raw_args) // 2
                    for seg in (raw_args[:mid], raw_args[mid:]):
                        semit({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": idx, "function": {"arguments": seg}}]}}], "backend": a.name})
                        if delay > 0:
                            time.sleep(delay)
                else:
                    semit({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": idx, "function": {"arguments": raw_args}}]}}], "backend": a.name})
            fin = turn.get("finish_reason") or ("tool_calls" if tcs else "stop")
            semit({"choices": [{"index": 0, "delta": {}, "finish_reason": fin}], "backend": a.name})
            usage = turn.get("usage")
            if usage:
                semit({"choices": [], "usage": usage, "backend": a.name})
            schunk("data: [DONE]\n\n"); self.wfile.write(b"0\r\n\r\n"); self.wfile.flush()
            return
        text = json.dumps(d.get("messages", ""))
        if "DIE" in text: os._exit(1)
        if "SLOW" in text: time.sleep(a.slow)
        if d.get("stream"):
            think = "THINK" in text
            usage = bool((d.get("stream_options") or {}).get("include_usage"))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream"); self.send_header("X-Backend", a.name)
            self.send_header("Transfer-Encoding", "chunked"); self.end_headers()
            def chunk(s):
                b = s.encode(); self.wfile.write(b"%x\r\n" % len(b) + b + b"\r\n"); self.wfile.flush()
            def emit(obj):
                chunk("data: " + json.dumps(obj) + "\n\n")
            if think:
                for w in ("thin", "king ", "about ", "this "):
                    emit({"choices": [{"delta": {"reasoning": w}}], "backend": a.name})
                    time.sleep(0.05)
                with mlock:
                    mstate["gen"] += 12.0
            if image_urls:
                emit({"choices": [{"delta": {"content": "saw %d image(s): " % len(image_urls)}}], "backend": a.name})
            for i in range(4):
                emit({"choices": [{"delta": {"content": "w%d " % i}}], "backend": a.name})
                time.sleep(0.15)
            if usage:
                ct = (12 if think else 8) + 4
                emit({"choices": [], "usage": {"prompt_tokens": 32, "completion_tokens": ct, "total_tokens": 32 + ct}, "backend": a.name})
                with mlock:
                    mstate["gen"] += float(ct)
            chunk("data: [DONE]\n\n"); self.wfile.write(b"0\r\n\r\n"); self.wfile.flush()
            return
        if _hooked("FAKE_SMOKE_500"):
            return self._json({"error": {"message": "fake engine failure", "type": "server_error"}}, 500)
        if image_urls:
            content = "saw %d image(s) from %s" % (len(image_urls), a.name)
        else:
            content = "" if _hooked("FAKE_SMOKE_EMPTY") else "hello from " + a.name
        self._json({"choices": [{"message": {"role": "assistant", "content": content}}], "backend": a.name})


ThreadingHTTPServer.daemon_threads = True
ThreadingHTTPServer((a.host or "127.0.0.1", a.port), H).serve_forever()
