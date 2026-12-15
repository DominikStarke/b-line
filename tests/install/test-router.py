#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
# Tests for scripts/bline-router.py against fake backends (tests/install/fake-backend.py). Host only, no GPU.
#   python3 -I tests/install/test-router.py [WORKDIR]
import http.client, json, os, signal, socket, subprocess, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
ROUTER = os.path.join(HERE, "..", "..", "scripts", "bline-router.py")
FAKE = os.path.join(HERE, "fake-backend.py")
work = sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp()
os.makedirs(work, exist_ok=True)
KEY = "bline-testkey-0123456789"
keyfile = os.path.join(work, "key"); open(keyfile, "w").write(KEY + "\n")
procs, results = [], []


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def spawn(cmd, **kw):
    p = subprocess.Popen(cmd, **kw); procs.append(p); return p


def wait_port(port, path="/health", t=10):
    end = time.time() + t
    while time.time() < end:
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=1); c.request("GET", path); r = c.getresponse(); r.read(); c.close()
            if r.status == 200: return
        except OSError: pass
        time.sleep(0.1)
    raise SystemExit("port %d did not come up" % port)


def backend(name, port=None, key=True):
    port = port or free_port()
    p = spawn([sys.executable, "-I", FAKE, "--port", str(port), "--name", name] + (["--key-file", keyfile] if key else []))
    wait_port(port); return port, p


def router(ports, extra=(), errfile=None):
    rp = free_port()
    cmd = [sys.executable, "-I", ROUTER, "--listen", "127.0.0.1:%d" % rp, "--key-file", keyfile, "--health-interval", "0.5",
           "--health-fails", "1"] + sum([["--backend", "http://127.0.0.1:%d" % p] for p in ports], []) + list(extra)
    p = spawn(cmd, stderr=open(errfile, "w") if errfile else None)
    wait_port(rp); return rp, p


def post(port, user, system=None, stream=False, key=KEY, path="/v1/chat/completions", extra_msgs=()):
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": user}] + list(extra_msgs)
    body = json.dumps({"model": "qwen4-35b-a3b", "messages": msgs, "stream": stream}).encode()
    h = {"Content-Type": "application/json"}
    if key: h["Authorization"] = "Bearer " + key
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    c.request("POST", path, body=body, headers=h)
    r = c.getresponse(); data = r.read(); c.close()
    return r.status, r.getheader("X-Backend"), data, r


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS  " if cond else "FAIL  ") + name + ((" -- " + str(detail)) if detail and not cond else ""))


def cleanup():
    for p in procs:
        try: p.kill()
        except Exception: pass


try:
    # 0 the handler turns Nagle off towards the client (small stream writes were held back: 1 user 296 -> 333 tok/s)
    import importlib.util, types
    sys.dont_write_bytecode = True   # no scripts/__pycache__ left in the tree
    spec = importlib.util.spec_from_file_location("bline_router", ROUTER); mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    H = mod.make_handler(None, KEY, types.SimpleNamespace(client_timeout=1))
    check("router handler sets TCP_NODELAY (disable_nagle_algorithm)", getattr(H, "disable_nagle_algorithm", False) is True)
    # F14a: the handler carries the teardown main() calls on SIGTERM, and it is safe with nothing started
    fn0 = getattr(H, "shutdown_resources", None)
    raised0 = None
    try:
        if fn0 is not None:
            fn0()
    except Exception as e:
        raised0 = type(e).__name__
    check("F14a: make_handler attaches a shutdown_resources that runs clean with nothing started",
          callable(fn0) and raised0 is None, (callable(fn0), raised0))
    # 1 non-stream passthrough + 2 key check + 8 /v1/models
    bp = [backend("b%d" % i) for i in range(3)]
    ports = [p for p, _ in bp]
    rp, _ = router(ports)
    st, who, data, _ = post(rp, "hi")
    check("non-stream passthrough", st == 200 and json.loads(data)["choices"][0]["message"]["content"].startswith("hello from b") and who in ("b0", "b1", "b2"))
    check("key: none -> 401", post(rp, "hi", key=None)[0] == 401)
    check("key: wrong -> 401", post(rp, "hi", key="nope")[0] == 401)
    c = http.client.HTTPConnection("127.0.0.1", rp); c.request("GET", "/health"); r = c.getresponse(); r.read()
    check("router /health needs no key", r.status == 200)
    c = http.client.HTTPConnection("127.0.0.1", rp); c.request("GET", "/v1/models"); r = c.getresponse(); r.read()
    check("/v1/models without key -> 401", r.status == 401)
    c = http.client.HTTPConnection("127.0.0.1", rp); c.request("GET", "/v1/models", headers={"Authorization": "Bearer " + KEY}); r = c.getresponse(); d = json.loads(r.read())
    check("/v1/models with key passes through", r.status == 200 and d["data"][0]["id"] == "qwen4-35b-a3b")

    # 2 streaming SSE passthrough, incremental
    body = json.dumps({"model": "m", "stream": True, "messages": [{"role": "user", "content": "stream please"}]}).encode()
    c = http.client.HTTPConnection("127.0.0.1", rp, timeout=30)
    t0 = time.time(); c.request("POST", "/v1/chat/completions", body=body, headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
    r = c.getresponse(); first = None; lines = []
    while True:
        ln = r.fp.readline()
        if not ln: break
        if ln.startswith(b"data: ") and first is None: first = time.time() - t0
        if ln.strip(): lines.append(ln.strip().decode())
    total = time.time() - t0; c.close()
    check("SSE stream: content type + 4 deltas + [DONE]", r.getheader("Content-Type") == "text/event-stream" and len(lines) == 5 and lines[-1] == "data: [DONE]", lines)
    check("SSE stream: first event arrives before the end (not buffered)", first is not None and first < total - 0.3, (first, total))

    # 4 stickiness
    seen = set()
    for i in range(8):
        seen.add(post(rp, "same first message", system="sys", extra_msgs=[{"role": "assistant", "content": "a%d" % i}, {"role": "user", "content": "later %d" % i}])[1])
    check("stickiness: one conversation -> one copy", len(seen) == 1, seen)
    spread = set(post(rp, "conversation number %d" % i, system="sys")[1] for i in range(24))
    check("stickiness: different conversations spread over copies", len(spread) >= 2, spread)

    # 5 least-busy: 3 slow distinct conversations at once land on 3 different copies
    out = {}
    def slow(i): out[i] = post(rp, "SLOW distinct %d" % i)[1]
    th = [threading.Thread(target=slow, args=(i,)) for i in range(3)]
    [t.start() for t in th]; [t.join() for t in th]
    check("least-busy: 3 concurrent -> 3 different copies", len(set(out.values())) == 3, out)

    # 6 dead backend skipped, comes back
    pinned = post(rp, "pin me", system="pin")[1]
    idx = int(pinned[1:]); port_dead, proc_dead = bp[idx]
    proc_dead.kill(); proc_dead.wait(); time.sleep(1.2)
    res = [post(rp, "after death %d" % i) for i in range(12)]
    check("dead copy: every request still succeeds", all(s == 200 for s, _, _, _ in res), [s for s, _, _, _ in res])
    check("dead copy: none is served by the dead one", all(w != pinned for _, w, _, _ in res))
    st, who, _, _ = post(rp, "pin me", system="pin")
    check("dead copy: its sticky conversation moves to a live copy", st == 200 and who != pinned, who)
    bp[idx] = backend(pinned, port=port_dead)
    time.sleep(1.5)
    back = set(post(rp, "after return %d" % i)[1] for i in range(30))
    check("dead copy: back in rotation after it answers /health again", pinned in back, back)
    # router still up when every copy is dead -> 503
    rp2, _ = router([ports[0]])
    bp[0][1].kill(); bp[0][1].wait(); time.sleep(1.2)
    st = post(rp2, "x")[0]
    check("all copies dead -> 503 (not a hang)", st == 503, st)
    c = http.client.HTTPConnection("127.0.0.1", rp2); c.request("GET", "/health"); r = c.getresponse(); r.read()
    check("router /health 503 when no copy is healthy", r.status == 503)

    # 7 backpressure
    b2 = [backend("c%d" % i) for i in range(2)]
    rp3, _ = router([p for p, _ in b2], ["--max-inflight", "1", "--queue-timeout", "1", "--max-queue", "1"])
    out = {}
    def slow2(i): out[i] = post(rp3, "SLOW busy %d" % i)
    th = [threading.Thread(target=slow2, args=(i,)) for i in range(2)]
    [t.start() for t in th]; time.sleep(0.4)
    t0 = time.time(); st, _, data, r = post(rp3, "third request"); dt = time.time() - t0
    check("all full: waits, then 429 with Retry-After", st == 429 and r.getheader("Retry-After") and 0.8 < dt < 1.4, (st, dt))
    [t.join() for t in th]
    check("all full: the two running requests finished fine", all(v[0] == 200 for v in out.values()), out)
    check("all full: a request after they finish is served", post(rp3, "after")[0] == 200)
    # queue wait that succeeds: one slot frees within the timeout
    rp4, _ = router([b2[0][0]], ["--max-inflight", "1", "--queue-timeout", "5", "--max-queue", "4"])
    t = threading.Thread(target=lambda: post(rp4, "SLOW hold")); t.start(); time.sleep(0.3)
    t0 = time.time(); st = post(rp4, "queued")[0]; dt = time.time() - t0
    t.join(timeout=20)
    check("queue: a waiting request is served when a slot frees", st == 200 and dt > 0.8, (st, dt))

    # 9 no body / key in the router log
    errf = os.path.join(work, "router.err")
    rp5, p5 = router([b2[1][0]], errfile=errf)
    post(rp5, "SECRET-MARKER-9f3a prompt text", system="SYSTEM-MARKER-77")
    check("wrong key -> 401", post(rp5, "x", key="WRONGKEY-MARKER")[0] == 401)
    time.sleep(0.3); p5.terminate(); p5.wait()
    log = open(errf).read()
    check("log: no request body, no key", all(m not in log for m in ("SECRET-MARKER", "SYSTEM-MARKER", KEY, "WRONGKEY-MARKER")) and "POST /v1/chat/completions 200" in log, log[:300])

    # the key is checked before the body is read: a client without the key that announces a big body gets 401 at once
    b3 = [backend("d%d" % i) for i in range(3)]
    rp6, p6 = router([p for p, _ in b3], ["--client-timeout", "1"])
    s_ = socket.create_connection(("127.0.0.1", rp6), timeout=5)
    s_.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: 100000000\r\n\r\n")
    t0 = time.time(); got = s_.recv(200); dt = time.time() - t0; s_.close()
    check("no key + a 100 MB body announced: 401 before any body is read", got.startswith(b"HTTP/1.1 401") and dt < 0.8, (got[:40], dt))
    # a client that announces a body and then sends nothing is dropped after --client-timeout
    s_ = socket.create_connection(("127.0.0.1", rp6), timeout=10)
    s_.sendall(("POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\nContent-Length: 50\r\n\r\n" % KEY).encode())
    t0 = time.time(); got = s_.recv(200); dt = time.time() - t0; s_.close()
    check("a client that stalls mid-body is dropped after --client-timeout (1 s)", got == b"" and 0.8 < dt < 3, (got[:40], dt))
    # Expect: 100-continue works end to end (the header is not passed on)
    c = http.client.HTTPConnection("127.0.0.1", rp6, timeout=10)
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "expect"}]}).encode()
    c.request("POST", "/v1/chat/completions", body=body, headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json", "Expect": "100-continue"})
    r = c.getresponse(); d = r.read(); c.close()
    check("Expect: 100-continue request is answered", r.status == 200 and b"hello from" in d, r.status)
    # keep-alive: two requests on one connection
    c = http.client.HTTPConnection("127.0.0.1", rp6, timeout=10)
    sts = []
    for i in range(2):
        c.request("POST", "/v1/chat/completions", body=json.dumps({"messages": [{"role": "user", "content": "ka %d" % i}]}).encode(),
                  headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
        r = c.getresponse(); r.read(); sts.append(r.status)
    c.close()
    check("keep-alive: two requests on one connection", sts == [200, 200], sts)
    # CORS preflight: no key needed, answered by a copy
    c = http.client.HTTPConnection("127.0.0.1", rp6, timeout=10); c.request("OPTIONS", "/v1/chat/completions"); r = c.getresponse(); r.read(); c.close()
    check("OPTIONS /v1/... without a key is passed to a copy (CORS preflight)", r.status == 204, r.status)
    # a client that goes away mid-stream: the copy's slot is given back, the copy stays up
    s_ = socket.create_connection(("127.0.0.1", rp6), timeout=10)
    sb = json.dumps({"model": "m", "stream": True, "messages": [{"role": "user", "content": "SLOW stream then leave"}]}).encode()
    s_.sendall(("POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % (KEY, len(sb))).encode() + sb)
    time.sleep(1.8); s_.recv(100); s_.close(); time.sleep(1.0)
    c = http.client.HTTPConnection("127.0.0.1", rp6); c.request("GET", "/router/status", headers={"Authorization": "Bearer " + KEY}); st6 = json.loads(c.getresponse().read())
    check("client gone mid-stream: no slot left in use, every copy still up", all(x["inflight"] == 0 and x["up"] for x in st6["copies"]), st6)
    # many at once: all answered, every slot given back
    res = {}
    def many(i): res[i] = post(rp6, "many %d" % i)[0]
    th = [threading.Thread(target=many, args=(i,)) for i in range(40)]
    [t.start() for t in th]; [t.join() for t in th]
    c = http.client.HTTPConnection("127.0.0.1", rp6); c.request("GET", "/router/status", headers={"Authorization": "Bearer " + KEY}); st6 = json.loads(c.getresponse().read())
    check("40 requests at once: all 200, all slots given back", all(v == 200 for v in res.values()) and all(x["inflight"] == 0 for x in st6["copies"]), (sorted(set(res.values())), st6))
    # the slot is given back before the client has the last bytes: a status read right after every reply never sees it in use
    # (it was released after the final write, so a fast client raced the release; the flake of "40 requests at once")
    stale = 0
    for i in range(300):
        post(rp6, "slot race %d" % i)
        c = http.client.HTTPConnection("127.0.0.1", rp6); c.request("GET", "/router/status", headers={"Authorization": "Bearer " + KEY})
        if any(x["inflight"] for x in json.loads(c.getresponse().read())["copies"]): stale += 1
        c.close()
    check("a status read right after a reply never sees its slot in use (300 replies)", stale == 0, stale)
    # HEAD keeps the copy's Content-Length
    c = http.client.HTTPConnection("127.0.0.1", rp6, timeout=10); c.request("HEAD", "/v1/models", headers={"Authorization": "Bearer " + KEY}); r = c.getresponse(); r.read(); c.close()
    check("HEAD /v1/models: Content-Length passed on", r.status == 200 and (r.getheader("Content-Length") or "0") != "0", r.getheaders())
    # GET /v1/models is not held behind full slots
    rp7, _ = router([b3[0][0]], ["--max-inflight", "1", "--queue-timeout", "3"])
    t = threading.Thread(target=lambda: post(rp7, "SLOW hold the only slot")); t.start(); time.sleep(0.3)
    t0 = time.time(); c = http.client.HTTPConnection("127.0.0.1", rp7, timeout=10)
    c.request("GET", "/v1/models", headers={"Authorization": "Bearer " + KEY}); r = c.getresponse(); r.read(); dt = time.time() - t0; c.close(); t.join()
    check("GET /v1/models while every slot is busy: answered at once", r.status == 200 and dt < 0.8, (r.status, dt))
    # a request that kills the copy that has it is answered 502 and not sent to the next copy (a poison request would
    # otherwise take every copy down in turn)
    st, _, _, _ = post(rp6, "DIE now")
    time.sleep(0.3)
    alive = sum(1 for _, pr in b3 if pr.poll() is None)
    check("a copy dies with the whole request: 502, not resent (the other copies live)", st == 502 and alive == 2, (st, alive))

    # --- sub-8: the /ui shell and /ui/api/status served by the router (spec section 2.4) ---
    # The shell is static and holds no secrets, so GET /ui needs no key; /ui/api/status names the key's
    # PATH and never its content, so it sits behind the same Bearer check as /v1/.
    def ui_get(port, path, key=None, method="GET"):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request(method, path, headers=({"Authorization": "Bearer " + key} if key else {}))
        r = c.getresponse(); body = r.read(); c.close()
        return r.status, dict(r.getheaders()), body

    _spec = importlib.util.spec_from_file_location("bline_ui_lib", os.path.join(HERE, "..", "..", "scripts", "bline_ui_lib.py"))
    _ui = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(_ui)
    SEC = dict(_ui.UI_SECURITY_HEADERS)          # the exact strings the spec pins, read from the lib itself

    b8 = backend("ui8")
    rp8, _ = router([b8[0]], errfile=os.path.join(work, "router8.err"))
    # 1 the shell: no key, 200, text/html, the security headers, and never the key itself; GET / -> 302 /ui
    st0, hd0, body0 = ui_get(rp8, "/")
    check("GET / without a key: 302 redirect to /ui with UI security headers",
          st0 == 302 and hd0.get("Location") == "/ui" and body0 == b"" and all(hd0.get(k) == v for k, v in SEC.items()),
          (st0, hd0.get("Location"), len(body0)))
    st0h, hd0h, body0h = ui_get(rp8, "/", method="HEAD")
    check("HEAD / without a key: 302 redirect to /ui, empty body",
          st0h == 302 and hd0h.get("Location") == "/ui" and body0h == b"", (st0h, hd0h.get("Location")))
    st, hd, body = ui_get(rp8, "/ui")
    check("GET /ui without a key: 200 text/html", st == 200 and hd.get("Content-Type") == "text/html; charset=utf-8", (st, hd.get("Content-Type")))
    check("GET /ui carries the section 2.4 security headers", all(hd.get(k) == v for k, v in SEC.items()), {k: hd.get(k) for k in SEC})
    check("GET /ui body is the installed shell and holds no key", b"<html" in body.lower() and KEY.encode() not in body, (len(body), KEY.encode() in body))
    st2, _, body2 = ui_get(rp8, "/ui/")
    check("GET /ui/ answers the same shell as /ui", st2 == 200 and body2 == body, st2)
    st3, hd3, body3 = ui_get(rp8, "/ui", method="HEAD")
    check("HEAD /ui: 200, Content-Length kept, no body", st3 == 200 and body3 == b"" and int(hd3.get("Content-Length") or 0) == len(body), (st3, hd3.get("Content-Length"), len(body)))
    # 2 /ui/api/status is behind the key, and its payload leaks the path only
    st, hd, body = ui_get(rp8, "/ui/api/status")
    check("GET /ui/api/status without a key: 401 + WWW-Authenticate: Bearer",
          st == 401 and hd.get("WWW-Authenticate") == "Bearer" and json.loads(body)["error"]["type"] == "authentication_error",
          (st, hd.get("WWW-Authenticate")))
    st, _, _ = ui_get(rp8, "/ui/api/status", key="bline-wrong-key-0123456789")
    check("GET /ui/api/status with the wrong key: 401", st == 401, st)
    st, hd, body = ui_get(rp8, "/ui/api/status", key=KEY)
    check("GET /ui/api/status with the key: 200 JSON + security headers",
          st == 200 and hd.get("Content-Type") == "application/json" and all(hd.get(k) == v for k, v in SEC.items()),
          (st, hd.get("Content-Type")))
    pay = json.loads(body)
    check("status payload: schema_version 1, mode router, this copy up",
          pay.get("schema_version") == 1 and pay.get("mode") == "router"
          and len(pay.get("copies", [])) == 1 and pay["copies"][0].get("up") is True, pay)
    check("status payload names the key's PATH only, never its content",
          pay.get("key_file_path") == keyfile and KEY.encode() not in body,
          (pay.get("key_file_path"), KEY.encode() in body))
    check("status payload api_base_url points at this router", pay.get("api_base_url") == "http://127.0.0.1:%d/v1" % rp8, pay.get("api_base_url"))
    # 3 the key never reaches the router's log (detail stays boolean so a failure cannot print it)
    time.sleep(0.2)
    log8 = open(os.path.join(work, "router8.err")).read()
    check("router log for the /ui routes holds no key material",
          KEY not in log8 and "Bearer" not in log8 and "Authorization" not in log8,
          {"key_in_log": KEY in log8, "bearer_in_log": "Bearer" in log8, "lines": len(log8.splitlines())})
    check("router log shows the /ui routes were served",
          all(s in log8 for s in ("/ 302", "/ui 200", "/ui/api/status 401", "/ui/api/status 200")),
          {s: s in log8 for s in ("/ 302", "/ui 200", "/ui/api/status 401", "/ui/api/status 200")})
    # 4 --no-ui turns both routes off (they fall through to the router's 404)
    rp8b, _ = router([b8[0]], ["--no-ui"], errfile=os.path.join(work, "router8b.err"))
    st0b, _, _ = ui_get(rp8b, "/")
    st, _, _ = ui_get(rp8b, "/ui")
    st2, _, _ = ui_get(rp8b, "/ui/api/status", key=KEY)
    check("--no-ui: /, /ui and /ui/api/status are gone (404)", st0b == 404 and st == 404 and st2 == 404, (st0b, st, st2))
    # 5 a missing shell degrades to 404; the status route does not read the shell, so it still works
    rp8c, _ = router([b8[0]], ["--ui-path", os.path.join(work, "no-such-index.html")], errfile=os.path.join(work, "router8c.err"))
    st, _, body = ui_get(rp8c, "/ui")
    st2, _, _ = ui_get(rp8c, "/ui/api/status", key=KEY)
    check("--ui-path missing: /ui is 404 NotFoundError, /ui/api/status still 200",
          st == 404 and json.loads(body)["error"]["type"] == "NotFoundError" and st2 == 200, (st, st2))

    # --- c643 F17: /ui/api/agent/turn must take the vision upload the Web UI allows (4 images x 6 MiB raw is
    # ~32 MiB of base64 in the JSON, and /v1/chat/completions accepts it). The old cap was 4 MiB. ------------
    def agent_setup(tag):
        h = os.path.join(work, "agent-" + tag)
        os.makedirs(h, mode=0o700, exist_ok=True)
        ws = os.path.join(work, "ws-" + tag)
        os.makedirs(ws, exist_ok=True)
        cfg = os.path.join(h, "agent.json")
        with open(cfg, "w") as f:
            json.dump({"enabled": True, "workspaces": [ws], "max_rounds": 4, "approval_timeout_s": 5.0}, f)
        os.chmod(cfg, 0o600)
        return ["--bline-home", h, "--sysfs", "", "--procfs", "", "--health-interval", "60",
                "--health-fails", "2", "--agent-keepalive", "3600"]

    def vision_turn(port, pad):
        """POST /ui/api/agent/turn with a base64 image of `pad` bytes: (status, content-type, sse lines)."""
        body = json.dumps({"model": "qwen4-35b-a3b", "mode": "chat", "messages": [{"role": "user", "content": [
            {"type": "text", "text": "what is in this image?"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * pad}}]}]}).encode()
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        try:
            c.request("POST", "/ui/api/agent/turn", body=body,
                      headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
            r = c.getresponse()
            st, ctype = r.status, r.getheader("Content-Type")
            lines = []
            while st == 200:
                ln = r.fp.readline()
                if not ln:
                    break
                lines.append(ln)
            return st, ctype, lines
        except OSError as e:
            # a server that refuses the body before reading it closes the connection under the sendall
            return "refused-before-body:%s" % type(e).__name__, None, []
        finally:
            c.close()

    ag_port, _ = backend("ag17")
    rp9, _ = router([ag_port], agent_setup("f17"))
    st9, ctype9, lines9 = vision_turn(rp9, 5 * 1024 * 1024)
    check("F17: a 5 MiB agent turn (base64 image) is answered 200 SSE, not 413 (the old cap was 4 MiB)",
          st9 == 200 and (ctype9 or "").startswith("text/event-stream") and any(b"turn_end" in x for x in lines9),
          (st9, ctype9, len(lines9)))
    # over the 36 MiB cap: the Content-Length is checked before the body is read, so the header alone is enough
    s9 = socket.create_connection(("127.0.0.1", rp9), timeout=10)
    s9.sendall(("POST /ui/api/agent/turn HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\n"
                "Content-Type: application/json\r\nContent-Length: 38000000\r\n\r\n" % KEY).encode())
    head9 = s9.recv(4096)
    while b"\r\n\r\n" in head9 and len(head9) < 8192:
        more = s9.recv(4096)
        if not more:
            break
        head9 += more
    s9.close()
    check("F17: a 38000000-byte agent turn body is refused with 413 (the cap is 36 MiB, not 256)",
          head9.startswith(b"HTTP/1.1 413") and b"36 MiB" in head9, head9[:120])

    # --- c643 F14a: SIGTERM must tear the children down. The benchmark runs in its own session
    # (start_new_session=True) and spawns a child of its own, so a router that dies on the signal leaves
    # both behind. Checked on bline-router.py AND on bline-ui.py, which shares the handler. ------------------
    def pid_running(pid):
        try:
            with open("/proc/%d/stat" % pid) as f:
                return f.read().rsplit(") ", 1)[1].split()[0] not in ("Z", "X")
        except OSError:
            return False

    bench_script = os.path.join(work, "fake-bench")
    pidfile = os.path.join(work, "bench.pids")
    with open(bench_script, "w") as f:
        f.write("#!/usr/bin/env python3\n"
                "import os, subprocess, sys, time\n"
                "kid = subprocess.Popen(['sleep', '300'])\n"
                "with open(os.environ['BLINE_FAKE_BENCH_PIDS'], 'w') as fh:\n"
                "    fh.write('%d %d %d\\n' % (os.getpid(), os.getpgid(0), kid.pid))\n"
                "time.sleep(300)\n")
    os.chmod(bench_script, 0o755)
    UI_SCRIPT = os.path.join(HERE, "..", "..", "scripts", "bline-ui.py")
    errfiles = []   # kept open: the child writes its teardown log here, the test reads it after the exit
    for tag, script in (("router", ROUTER), ("ui", UI_SCRIPT)):
        open(pidfile, "w").write("")
        runs = os.path.join(work, "runs-" + tag)
        os.makedirs(runs, exist_ok=True)
        bport, _ = backend(tag + "14")
        rp = free_port()
        errf = os.path.join(work, "sigterm-%s.err" % tag)
        errh = open(errf, "w")
        errfiles.append(errh)
        p = spawn([sys.executable, "-I", script, "--listen", "127.0.0.1:%d" % rp, "--key-file", keyfile,
                   "--health-interval", "0.5", "--health-fails", "1", "--backend", "http://127.0.0.1:%d" % bport,
                   "--bench-bin", bench_script, "--bench-runs", runs], stderr=errh,
                  env=dict(os.environ, BLINE_FAKE_BENCH_PIDS=pidfile))
        wait_port(rp)
        c = http.client.HTTPConnection("127.0.0.1", rp, timeout=10)
        c.request("POST", "/ui/api/bench", body=json.dumps({"action": "start"}).encode(),
                  headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
        st_b = c.getresponse().read()
        c.close()
        end = time.time() + 5
        pids = []
        while time.time() < end:
            txt = open(pidfile).read().split()
            if len(txt) == 3:
                pids = [int(x) for x in txt]
                break
            time.sleep(0.05)
        check("F14a %s: the fake benchmark started in its own session" % tag,
              len(pids) == 3 and pid_running(pids[0]) and pid_running(pids[2]), (st_b[:60], pids))
        t0 = time.time()
        p.send_signal(signal.SIGTERM)
        try:
            rc = p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            rc = "still running after 5 s"
            p.kill()
            p.wait()
        dt = time.time() - t0
        check("F14a %s: SIGTERM ends the server cleanly (exit 0) within 5 s" % tag, rc == 0, (rc, round(dt, 2)))
        left = [x for x in pids if pid_running(x)]
        check("F14a %s: the benchmark and the child it spawned are gone (no orphan session left)" % tag,
              not left, {"pids": pids, "left": left})
        for x in left:
            try:
                os.kill(x, signal.SIGKILL)
            except OSError:
                pass
        # the teardown log of a clean stop: a benchmark that died on the SIGTERM is the desired outcome, so no
        # ProcessLookupError and no "shutdown: bench ..." line may appear in stderr
        err_txt = open(errf).read()
        check("F14a %s: clean SIGTERM teardown logs no ProcessLookupError and no 'shutdown: bench' line" % tag,
              "ProcessLookupError" not in err_txt and "shutdown: bench" not in err_txt, err_txt[-400:])

    # --- c643 F18: a benchmark that is ONE process (no children of its own) leaves an empty process group the
    # moment it exits on SIGTERM, and os.killpg on a group with no members raises ProcessLookupError. That used to
    # be logged on every clean stop. The teardown must treat a dead group as success, not as an error. ----------
    solo_script = os.path.join(work, "fake-bench-solo")
    with open(solo_script, "w") as f:
        f.write("#!/usr/bin/env python3\n"
                "import os, time\n"
                "with open(os.environ['BLINE_FAKE_BENCH_PIDS'], 'w') as fh:\n"
                "    fh.write('%d\\n' % os.getpid())\n"
                "time.sleep(300)\n")
    os.chmod(solo_script, 0o755)
    open(pidfile, "w").write("")
    sbport, _ = backend("solo18")
    srp = free_port()
    serr = os.path.join(work, "sigterm-solo.err")
    srh = open(serr, "w")
    errfiles.append(srh)
    sp = spawn([sys.executable, "-I", ROUTER, "--listen", "127.0.0.1:%d" % srp, "--key-file", keyfile,
                "--health-interval", "0.5", "--health-fails", "1", "--backend", "http://127.0.0.1:%d" % sbport,
                "--bench-bin", solo_script, "--bench-runs", os.path.join(work, "runs-solo")], stderr=srh,
               env=dict(os.environ, BLINE_FAKE_BENCH_PIDS=pidfile))
    wait_port(srp)
    c = http.client.HTTPConnection("127.0.0.1", srp, timeout=10)
    c.request("POST", "/ui/api/bench", body=json.dumps({"action": "start"}).encode(),
              headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
    c.getresponse().read()
    c.close()
    end = time.time() + 5
    solo = []
    while time.time() < end:
        txt = open(pidfile).read().split()
        if len(txt) == 1:
            solo = [int(txt[0])]
            break
        time.sleep(0.05)
    check("F18: the one-process fake benchmark started in its own session",
          len(solo) == 1 and pid_running(solo[0]), solo)
    sp.send_signal(signal.SIGTERM)
    try:
        rc18 = sp.wait(timeout=5)
    except subprocess.TimeoutExpired:
        rc18 = "still running after 5 s"
        sp.kill()
        sp.wait()
    check("F18: SIGTERM ends the server cleanly (exit 0) with a one-process benchmark", rc18 == 0, rc18)
    err18 = open(serr).read()
    check("F18: a clean stop of a one-process benchmark logs no ProcessLookupError and no 'shutdown: bench' line",
          "ProcessLookupError" not in err18 and "shutdown: bench" not in err18, err18[-400:])

    # --- c643 F18b: with XEN_ROUTER_MAX_BODY capped below 1 MiB the agent-turn 413 must name the limit in bytes:
    # "%d MiB" % (max_turn // 1048576) prints "0 MiB" for any cap under 1 MiB. Over HTTP the generic body cap
    # (n > MAX_BODY, refused before the route is reached) answers first, so the agent-turn wording is checked on
    # the module's own formatter; the request below proves the sub-1 MiB cap is honoured end to end. -----------
    bb18, _ = backend("b18b")
    rb18 = free_port()
    pb18 = spawn([sys.executable, "-I", ROUTER, "--listen", "127.0.0.1:%d" % rb18, "--key-file", keyfile,
                  "--backend", "http://127.0.0.1:%d" % bb18] + agent_setup("f18b"),
                 env=dict(os.environ, XEN_ROUTER_MAX_BODY=str(512 * 1024)))
    wait_port(rb18)
    sb = socket.create_connection(("127.0.0.1", rb18), timeout=10)
    sb.settimeout(2.0)
    # the cap is checked from Content-Length before the body is read, so the header alone is enough
    sb.sendall(("POST /ui/api/agent/turn HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\n"
                "Content-Type: application/json\r\nContent-Length: 600000\r\n\r\n" % KEY).encode())
    buf18 = b""
    try:
        while len(buf18) < 8192:
            more = sb.recv(4096)
            if not more:
                break
            buf18 += more
            if b"\r\n\r\n" in buf18 and len(buf18) > 200:
                break
    except OSError:
        pass   # the server may close, or go quiet after the answer: what arrived is what the client saw
    sb.close()
    check("F18b: a 600000-byte agent turn under a 512 KiB cap is refused 413 and never says '0 MiB'",
          buf18.startswith(b"HTTP/1.1 413") and b"0 MiB" not in buf18, buf18[:200])
    check("F18b: the agent-turn cap reads '36 MiB' at 36 MiB and exact bytes under 1 MiB (never '0 MiB')",
          mod.turn_limit_text(36 * 1024 * 1024) == "36 MiB"
          and mod.turn_limit_text(1024 * 1024) == "1 MiB"
          and mod.turn_limit_text(512 * 1024) == "524288 bytes"
          and mod.turn_limit_text(1048575) == "1048575 bytes",
          [mod.turn_limit_text(x) for x in (36 * 1024 * 1024, 1024 * 1024, 512 * 1024, 1048575)])

    # --- c649 N2: SIGTERM must not orphan an in-flight grep worker -------------------------------
    # SLOW_PAT is 16 sequential quantifiers with no nested group, so it PASSES _check_regex_safe, yet
    # it backtracks for ~5.9 s inside the _RegexMatchWorker child on "a"*16+"!" (measured twice:
    # 5.90 s / 5.87 s). A real child is therefore alive when SIGTERM lands, and shutdown_resources()
    # has to kill it: the turn runs on a daemon handler thread that never reaches its own finally:.
    SLOW_PAT = "a*" * 16 + "b"

    def children_of(pid, only_c=True):
        """Live child pids of `pid`; only_c keeps just the `-c` children (the grep worker)."""
        out = []
        for e in os.listdir("/proc"):
            if not e.isdigit():
                continue
            try:
                with open("/proc/%s/stat" % e) as f:
                    ppid = int(f.read().rsplit(") ", 1)[1].split()[1])
                if ppid != int(pid):
                    continue
                if only_c and b"-c" not in open("/proc/%s/cmdline" % e, "rb").read():
                    continue
                out.append(int(e))
            except (OSError, IndexError, ValueError):
                continue
        return out

    n2_home = os.path.join(work, "n2-home")
    n2_ws = os.path.join(work, "n2-ws")
    os.makedirs(n2_home, mode=0o700, exist_ok=True)
    os.makedirs(n2_ws, exist_ok=True)
    with open(os.path.join(n2_ws, "bomb.txt"), "w") as f:
        f.write("a" * 16 + "!\n")
    n2_cfg = os.path.join(n2_home, "agent.json")
    with open(n2_cfg, "w") as f:
        json.dump({"enabled": True, "workspaces": [n2_ws], "max_rounds": 4,
                   "approval_timeout_s": 5.0, "grep_regex_timeout_s": 30}, f)
    os.chmod(n2_cfg, 0o600)
    n2_port = free_port()
    n2_backend = spawn([sys.executable, "-I", FAKE, "--port", str(n2_port), "--name", "n2ag",
                        "--key-file", keyfile, "--script-mode"])
    wait_port(n2_port)
    c = http.client.HTTPConnection("127.0.0.1", n2_port, timeout=10)
    c.request("POST", "/fake/script", body=json.dumps({"turns": [
        {"tool_calls": [{"id": "n2g1", "name": "grep_text",
                         "arguments": {"query": SLOW_PAT, "regex": True, "path": "bomb.txt"}}]},
        {"content": "done"}]}).encode(), headers={"Content-Type": "application/json"})
    c.getresponse().read(); c.close()
    n2rp = free_port()
    n2err = os.path.join(work, "sigterm-n2.err")
    n2h = open(n2err, "w")     # kept open for the life of the test: the child writes its log here
    n2p = spawn([sys.executable, "-I", ROUTER, "--listen", "127.0.0.1:%d" % n2rp, "--key-file", keyfile,
                 "--health-interval", "60", "--health-fails", "2",
                 "--backend", "http://127.0.0.1:%d" % n2_port, "--bline-home", n2_home,
                 "--sysfs", "", "--procfs", ""], stderr=n2h)
    wait_port(n2rp)
    n2_stop = threading.Event()

    def n2_turn():
        try:
            cc = http.client.HTTPConnection("127.0.0.1", n2rp, timeout=60)
            cc.request("POST", "/ui/api/agent/turn",
                       body=json.dumps({"model": "qwen4-35b-a3b", "mode": "plan",
                                        "messages": [{"role": "user", "content": "grep the bomb"}]}).encode(),
                       headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
            rr = cc.getresponse()
            while not n2_stop.is_set() and rr.fp.readline():
                pass
            cc.close()
        except OSError:
            pass

    n2_th = threading.Thread(target=n2_turn, daemon=True)
    n2_th.start()
    kids = []
    end = time.time() + 15
    while time.time() < end and not kids:
        kids = children_of(n2p.pid)
        time.sleep(0.05)
    check("N2: a real _RegexMatchWorker child is running under the router during the turn",
          bool(kids) and all(pid_running(x) for x in kids), kids)
    n2_stop.set()
    n2p.send_signal(signal.SIGTERM)
    time.sleep(1.5)
    fast_orphans = [x for x in kids if pid_running(x)]
    check("N2: 1.5 s after SIGTERM every grep worker child is already dead (not mid-backtrack)",
          not fast_orphans, {"kids": kids, "still_running": fast_orphans})
    t0 = time.time()
    try:
        rc_n2 = n2p.wait(timeout=20)
    except subprocess.TimeoutExpired:
        rc_n2 = "still running after 20 s"
        n2p.kill()
        n2p.wait()
    dt_n2 = time.time() - t0
    late_orphans = [x for x in kids if pid_running(x)]
    check("N2: SIGTERM ends the router cleanly (exit 0) with 0 orphaned grep workers",
          rc_n2 == 0 and not late_orphans, {"rc": rc_n2, "dt": round(dt_n2, 2), "kids": kids,
                                            "orphans": late_orphans})
    for x in kids:
        if pid_running(x):
            try:
                os.kill(x, signal.SIGKILL)
            except OSError:
                pass
    n2_th.join(5)
    n2log = open(n2err).read()
    check("N2: the clean SIGTERM teardown logs no 'shutdown: agent.close' failure",
          "shutdown: agent.close" not in n2log, n2log[-300:])

    # key file empty -> refuses to start
    open(os.path.join(work, "empty"), "w").write("\n")
    try:
        r = subprocess.run([sys.executable, "-I", ROUTER, "--key-file", os.path.join(work, "empty"), "--backend", "http://127.0.0.1:1"], capture_output=True, text=True, timeout=10)
        check("empty key file -> refuses to start", r.returncode != 0 and "empty" in r.stderr)
    except subprocess.TimeoutExpired:
        check("empty key file -> refuses to start", False, "it started")
    try:
        r = subprocess.run([sys.executable, "-I", ROUTER, "--no-auth", "--listen", "0.0.0.0:1", "--backend", "http://127.0.0.1:1"], capture_output=True, text=True, timeout=10)
        check("--no-auth on a network address -> refuses to start", r.returncode != 0 and "only on 127.0.0.1" in r.stderr)
    except subprocess.TimeoutExpired:
        check("--no-auth on a network address -> refuses to start", False, "it started")
finally:
    cleanup()

bad = [n for n, ok in results if not ok]
print("\n%d checks, %d failed" % (len(results), len(bad)))
sys.exit(1 if bad else 0)
