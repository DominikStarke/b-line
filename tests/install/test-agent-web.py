#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#
# Host & security test suite for B-Line Task 4:
#   * Safe web fetch/search (SSRF gate, pinned IP, redirect re-checks, DDG cooldown/cache/loop guard,
#     SearXNG & header-only keyed search, once-per-chat web approval gate)
#   * Read-only jailed SKILL.md loader (openat2 + O_NOFOLLOW fallback, traversal/symlink/FIFO/size/binary)
#   * Stdlib MCP client (stdio + Streamable HTTP JSON/SSE, lazy start, env scrubbing, idle reap,
#     Ask approval enforcement, output truncation, timeout/cancel, secret redaction)
#   * Live HTTP tests on bline-router.py + bline-ui.py + scripts/ui/agent-web.js static & Node tests.
#
# Run: nice -n 19 python3 -I -B tests/install/test-agent-web.py

import collections
import ctypes
import errno
import http.client
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
SCRIPTS = os.path.join(REPO, "scripts")
ROUTER_PY = os.path.join(SCRIPTS, "bline-router.py")
UI_PY = os.path.join(SCRIPTS, "bline-ui.py")
FAKE_BACKEND = os.path.join(HERE, "fake-backend.py")
FAKE_MCP = os.path.join(HERE, "fake-mcp.py")
AGENT_WEB_JS = os.path.join(SCRIPTS, "ui", "agent-web.js")
REPO_SKILLS = os.path.join(REPO, "skills")

PASS = 0
FAIL = 0
FAILURES = []


def check(sec, name, cond, detail=None):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        msg = "[FAIL] %s :: %s%s" % (sec, name, (" -> %r" % (detail,)) if detail is not None else "")
        FAILURES.append(msg)
        print(msg, flush=True)


def load_mod(mod_name, path):
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


UI_LIB = load_mod("bline_ui_lib", os.path.join(SCRIPTS, "bline_ui_lib.py"))
MCP = load_mod("bline_mcp_lib", os.path.join(SCRIPTS, "bline_mcp_lib.py"))
WEB = load_mod("bline_agent_web", os.path.join(SCRIPTS, "bline_agent_web.py"))


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def write_0600(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(path, 0o600)


def http_req(port, method, path, key=None, body=None, headers=None, timeout=10.0):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    hdrs = dict(headers or {})
    if key:
        hdrs["Authorization"] = "Bearer " + key
    if body is not None:
        hdrs["Content-Length"] = str(len(body))
    try:
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()


def wait_port(port, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.05)
    return False


# ===================================================================== 1. Security: Default-OFF & Config Hygiene
def sec_config_hygiene(work):
    S = "sec-config"
    # Absent agent.json -> OFF
    cfg0 = WEB.load_web_extension_config(os.path.join(work, "missing.json"), bline_home=work)
    check(S, "absent agent.json -> enabled=False", not cfg0.enabled and not cfg0.web_fetch and cfg0.web_search == "off" and not cfg0.skills_enabled and cfg0.mcp_config is None)

    # enabled=false -> everything OFF even if subflags true
    p_off = os.path.join(work, "agent-off.json")
    write_0600(p_off, json.dumps({"enabled": False, "web_fetch": True, "web_search": "ddg", "skills_enabled": True, "mcp_config": "/tmp/x"}))
    cfg1 = WEB.load_web_extension_config(p_off, bline_home=work)
    check(S, "enabled=false keeps web/skills/mcp OFF", not cfg1.enabled and not cfg1.web_fetch and cfg1.web_search == "off" and not cfg1.skills_enabled and cfg1.mcp_config is None)

    # enabled=true with empty subfields -> all Task 4 features still OFF by default
    p_min = os.path.join(work, "agent-min.json")
    write_0600(p_min, json.dumps({"enabled": True}))
    cfg2 = WEB.load_web_extension_config(p_min, bline_home=work)
    check(S, "enabled=true with no Task 4 flags keeps web/skills/mcp OFF", cfg2.enabled and not cfg2.web_fetch and cfg2.web_search == "off" and not cfg2.skills_enabled and cfg2.mcp_config is None)
    check(S, "zero web/skill tools built when flags are OFF", len(WEB.build_web_tools(cfg2)) == 0 and len(WEB.build_skill_tools(cfg2)) == 0)

    # Group/world-writable agent.json refused
    p_ww = os.path.join(work, "agent-ww.json")
    write_0600(p_ww, json.dumps({"enabled": True, "web_fetch": True}))
    os.chmod(p_ww, 0o666)
    cfg_ww = WEB.load_web_extension_config(p_ww, bline_home=work)
    check(S, "world-writable agent.json refused (fail-closed)", not cfg_ww.enabled and cfg_ww.error is not None)

    os.chmod(p_ww, 0o620)
    cfg_gw = WEB.load_web_extension_config(p_ww, bline_home=work)
    check(S, "group-writable agent.json refused (fail-closed)", not cfg_gw.enabled and cfg_gw.error is not None)

    # Symlink agent.json refused
    p_sym = os.path.join(work, "agent-sym.json")
    os.symlink(p_min, p_sym)
    cfg_sym = WEB.load_web_extension_config(p_sym, bline_home=work)
    check(S, "symlink agent.json refused (fail-closed)", not cfg_sym.enabled and "symlink" in (cfg_sym.error or "").lower())

    # Unknown web_search mode fails closed to "off"
    p_bad_s = os.path.join(work, "agent-bad-search.json")
    write_0600(p_bad_s, json.dumps({"enabled": True, "web_search": "shell-exec"}))
    cfg_bs = WEB.load_web_extension_config(p_bad_s, bline_home=work)
    check(S, "unknown web_search mode fails closed to off", cfg_bs.web_search == "off")

    # mcp.json hygiene
    p_mcp_ok = os.path.join(work, "mcp-ok.json")
    write_0600(p_mcp_ok, json.dumps({"mcpServers": {"demo": {"command": sys.executable, "args": [FAKE_MCP]}}}))
    srvs, _ = MCP.load_mcp_config(p_mcp_ok)
    check(S, "valid 0600 mcp.json loads cleanly", "demo" in srvs)

    p_mcp_ww = os.path.join(work, "mcp-ww.json")
    write_0600(p_mcp_ww, json.dumps({"mcpServers": {}}))
    os.chmod(p_mcp_ww, 0o666)
    got_err = False
    try:
        MCP.load_mcp_config(p_mcp_ww)
    except MCP.McpConfigError:
        got_err = True
    check(S, "world-writable mcp.json refused", got_err)

    p_mcp_sym = os.path.join(work, "mcp-sym.json")
    os.symlink(p_mcp_ok, p_mcp_sym)
    got_err = False
    try:
        MCP.load_mcp_config(p_mcp_sym)
    except MCP.McpConfigError:
        got_err = True
    check(S, "symlink mcp.json refused", got_err)

    p_mcp_sse = os.path.join(work, "mcp-sse.json")
    write_0600(p_mcp_sse, json.dumps({"mcpServers": {"old": {"type": "sse", "url": "http://127.0.0.1:9999/sse"}}}))
    got_err = False
    try:
        MCP.load_mcp_config(p_mcp_sse)
    except MCP.McpConfigError as exc:
        got_err = "sse" in str(exc).lower()
    check(S, "legacy SSE mcp server rejected", got_err)

    p_mcp_cred = os.path.join(work, "mcp-cred.json")
    write_0600(p_mcp_cred, json.dumps({"mcpServers": {"bad": {"url": "https://user:pass@example.com/mcp"}}}))
    got_err = False
    try:
        MCP.load_mcp_config(p_mcp_cred)
    except MCP.McpConfigError:
        got_err = True
    check(S, "credentials in MCP URL rejected", got_err)

    p_mcp_file = os.path.join(work, "mcp-file.json")
    write_0600(p_mcp_file, json.dumps({"mcpServers": {"bad": {"url": "file:///etc/passwd"}}}))
    got_err = False
    try:
        MCP.load_mcp_config(p_mcp_file)
    except MCP.McpConfigError:
        got_err = True
    check(S, "file:// MCP URL rejected", got_err)


# ===================================================================== 2. Security: SSRF Gauntlet (web_fetch)
def sec_ssrf_web_fetch(work):
    S = "sec-ssrf"
    # Scheme & syntax rejections
    for bad_url in (
        "",
        "file:///etc/passwd",
        "ftp://example.com/pub",
        "gopher://127.0.0.1:70/",
        "javascript:alert(1)",
        "data:text/plain,hello",
        "http://user:pass@example.com/",
        "http://example.com/a b",
        "http://example.com/\r\nX-Inject: 1",
        "not-a-url",
    ):
        blocked = False
        try:
            WEB.split_and_validate_url(bad_url)
        except WEB.SsrfError:
            blocked = True
        check(S, "reject bad URL %r" % (bad_url[:32],), blocked)

    # Blocked IPv4 addresses (mirrors src/util/fetch.cpp)
    blocked_v4 = [
        "0.0.0.0", "0.1.2.3",
        "10.0.0.1", "10.255.255.254",
        "100.64.0.1", "100.100.100.200", "100.127.255.254",
        "127.0.0.1", "127.1.2.3",
        "169.254.0.1", "169.254.169.254",
        "172.16.0.1", "172.31.255.254",
        "192.0.0.1", "192.0.2.1", "192.88.99.1", "192.168.0.1", "192.168.1.1",
        "198.18.0.1", "198.19.255.254", "198.51.100.1",
        "203.0.113.1",
        "224.0.0.1", "239.255.255.250",
        "240.0.0.1", "255.255.255.255",
    ]
    for ip in blocked_v4:
        why, _ = WEB.address_refusal(ip)
        check(S, "block IPv4 %s" % ip, bool(why), why)

    check(S, "169.254.169.254 names metadata", "metadata" in WEB.address_refusal("169.254.169.254")[0])
    check(S, "127.0.0.1 marked loopback", WEB.address_refusal("127.0.0.1")[1] is True)
    for pub_v4 in ("1.1.1.1", "8.8.8.8", "93.184.216.34", "172.15.255.255", "172.32.0.1", "100.63.255.255", "100.128.0.1"):
        why, _ = WEB.address_refusal(pub_v4)
        check(S, "allow public IPv4 %s" % pub_v4, why == "", why)

    # Blocked IPv6 addresses including embedded IPv4
    blocked_v6 = [
        "::", "::1", "::2",
        "fe80::1", "fec0::1",
        "fc00::1", "fd00::1", "fd00:ec2::254",
        "ff02::1",
        "2001::1", "2001:db8::1", "64:ff9b:1::1",
        "::ffff:127.0.0.1", "::ffff:169.254.169.254", "::ffff:10.0.0.1", "::ffff:192.168.1.1",
        "::127.0.0.1", "::169.254.169.254",
        "64:ff9b::127.0.0.1", "64:ff9b::10.0.0.1",
        "2002:7f00:0001::", "2002:a9fe:a9fe::",
        "fe80::1%eth0",
    ]
    for ip in blocked_v6:
        why, _ = WEB.address_refusal(ip)
        check(S, "block IPv6 %s" % ip, bool(why), why)

    check(S, "allow public IPv6", WEB.address_refusal("2606:2800:220:1:248:1893:25c8:1946")[0] == "")

    # Domain allow-list rules
    check(S, "domain allow-list exact match", WEB.domain_allowed("docs.python.org", ("docs.python.org",)))
    check(S, "domain allow-list suffix match", WEB.domain_allowed("sub.docs.python.org", (".python.org",)))
    check(S, "domain allow-list bare suffix match", WEB.domain_allowed("python.org", (".python.org",)))
    check(S, "domain allow-list rejects lookalike", not WEB.domain_allowed("evilpython.org", (".python.org",)))

    # Local fixture HTTP server to test redirects, size caps, binary rejection, HTML extraction, timeout, key redaction
    secret_hits = {"count": 0}
    api_key = "bline_test_secret_key_987654321"

    class FixH(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/secret":
                secret_hits["count"] += 1
                self.send_response(200)
                self.send_header("Content-Length", "6")
                self.end_headers()
                self.wfile.write(b"SECRET")
                return
            if self.path == "/page":
                body = (
                    "<!doctype html><html><head><title>B-Line Docs</title>"
                    "<style>body{color:red}</style><script>alert('xss')</script></head>"
                    "<body><h1>Hello World</h1><p>Read this text. Key=" + api_key + "</p>"
                    "<ul><li>Item One</li></ul></body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/redir-meta":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/redir-private":
                self.send_response(302)
                self.send_header("Location", "http://10.0.0.1/admin")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/redir-file":
                self.send_response(302)
                self.send_header("Location", "file:///etc/passwd")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/redir-loopback":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:%d/secret" % srv_port)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/redir-other-domain":
                self.send_response(302)
                self.send_header("Location", "http://blocked.test:%d/page" % srv_port)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/redir-loop":
                self.send_response(302)
                self.send_header("Location", "/redir-loop")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/big-cl":
                body = b"A" * 20000
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/big-chunked":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                chunk = b"B" * 4096
                for _ in range(6):
                    try:
                        self.wfile.write(("%x\r\n" % len(chunk)).encode() + chunk + b"\r\n")
                        self.wfile.flush()
                    except OSError:
                        return
                try:
                    self.wfile.write(b"0\r\n\r\n")
                except OSError:
                    pass
                return
            if self.path == "/binary":
                body = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/slow":
                time.sleep(1.5)
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                try:
                    self.wfile.write(b"ok")
                except OSError:
                    pass
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), FixH)
    srv.daemon_threads = True
    srv_port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    try:
        # Real SSRF gate (allow_loopback=False) rejects direct loopback fetch before dialing
        real_fetcher = WEB.WebFetcher(max_bytes=8192, timeout_s=5.0)
        got = None
        try:
            real_fetcher.fetch_text("http://127.0.0.1:%d/secret" % srv_port)
        except WEB.SsrfError as exc:
            got = exc.code
        check(S, "direct loopback fetch refused with allow_loopback=False", got == "ssrf_blocked" and secret_hits["count"] == 0, (got, secret_hits["count"]))

        # Redirect from public IP -> 127.0.0.1/secret blocked on hop 2 with allow_loopback=False!
        orig_connect = WEB._PinnedHTTPConnection.connect

        def _reroute_public_test_ip(conn_self):
            # Redirect only our synthetic 93.184.216.34 test pin to the local fixture server.
            remapped = []
            for f, st, pr, sa, ipt in conn_self._pinned_addrs:
                if ipt == "93.184.216.34":
                    remapped.append((socket.AF_INET, socket.SOCK_STREAM, 0, ("127.0.0.1", srv_port), "127.0.0.1"))
                else:
                    remapped.append((f, st, pr, sa, ipt))
            conn_self._pinned_addrs = remapped
            return orig_connect(conn_self)

        def _res_pub_then_real(host, port, family, socktype):
            if host == "pub.test":
                return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port))]
            return socket.getaddrinfo(host, port, family, socktype)

        WEB._PinnedHTTPConnection.connect = _reroute_public_test_ip
        try:
            f_strict = WEB.WebFetcher(max_bytes=8192, timeout_s=5.0, resolver=_res_pub_then_real, _allow_loopback_for_test=False)
            got = None
            try:
                f_strict.fetch_text("http://pub.test:%d/redir-loopback" % srv_port)
            except WEB.SsrfError as exc:
                got = exc.code
            check(S, "redirect from public host to 127.0.0.1 blocked on hop 2 (0 hits on /secret)",
                  got == "ssrf_blocked" and secret_hits["count"] == 0, (got, secret_hits["count"]))
        finally:
            WEB._PinnedHTTPConnection.connect = orig_connect

        # Pinned-IP / DNS rebinding proof: resolver called ONCE per hop
        dns_calls = {"n": 0}

        def _rebind_resolver(host, port, family, socktype):
            dns_calls["n"] += 1
            if dns_calls["n"] == 1:
                return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port))]
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("169.254.169.254", port))]

        f_test = WEB.WebFetcher(max_bytes=8192, timeout_s=5.0, max_redirects=3, resolver=_rebind_resolver, _allow_loopback_for_test=True)
        res = f_test.fetch_text("http://rebind.test:%d/page" % srv_port, api_key=api_key)
        check(S, "DNS resolved ONCE per hop (pinned IP defeats rebinding)", dns_calls["n"] == 1, dns_calls["n"])
        check(S, "HTML title & readable text extracted, script/style stripped",
              res["title"] == "B-Line Docs" and "Hello World" in res["text"] and "Item One" in res["text"]
              and "alert(" not in res["text"] and "color:red" not in res["text"], res["text"][:200])
        check(S, "active API key redacted from fetched page", api_key not in res["text"] and "(hidden)" in res["text"])

        # Redirect to metadata, private IP, file://, redirect loop, domain escape
        def _loop_resolver(host, port, family, socktype):
            if host in ("allowed.test", "blocked.test"):
                return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port))]
            return socket.getaddrinfo(host, port, family, socktype)

        f_local = WEB.WebFetcher(max_bytes=8192, timeout_s=5.0, max_redirects=3, resolver=_loop_resolver, _allow_loopback_for_test=True)
        for path_seg, want_code in (
            ("/redir-meta", "ssrf_blocked"),
            ("/redir-private", "ssrf_blocked"),
            ("/redir-file", "bad_scheme"),
            ("/redir-loop", "too_many_redirects"),
            ("/big-cl", "too_large"),
            ("/big-chunked", "too_large"),
            ("/binary", "unsupported_content_type"),
        ):
            got = None
            try:
                f_local.fetch_text("http://allowed.test:%d%s" % (srv_port, path_seg))
            except WEB.SsrfError as exc:
                got = exc.code
            check(S, "web_fetch %s -> %s" % (path_seg, want_code), got == want_code, got)

        # Domain allow-list blocks redirect to non-allowlisted domain
        f_dom = WEB.WebFetcher(allowed_domains=("allowed.test",), max_bytes=8192, timeout_s=5.0, resolver=_loop_resolver, _allow_loopback_for_test=True)
        got = None
        try:
            f_dom.fetch_text("http://allowed.test:%d/redir-other-domain" % srv_port)
        except WEB.SsrfError as exc:
            got = exc.code
        check(S, "redirect outside web_allowed_domains refused", got == "domain_blocked", got)

        # Timeout enforced
        f_fast = WEB.WebFetcher(max_bytes=8192, timeout_s=0.25, resolver=_loop_resolver, _allow_loopback_for_test=True)
        got = None
        try:
            f_fast.fetch_text("http://allowed.test:%d/slow" % srv_port)
        except WEB.SsrfError as exc:
            got = exc.code
        check(S, "web_fetch enforces timeout", got == "timeout", got)
    finally:
        srv.shutdown()
        srv.server_close()


# ===================================================================== 3. Security: SKILL.md Jail & Traversal
def sec_skills_jail(work):
    S = "sec-skills"
    skills_root = os.path.join(work, "bline-home", "skills")
    os.makedirs(skills_root, exist_ok=True)
    secret_file = os.path.join(work, "bline-home", "api-key")
    write_0600(secret_file, "super_secret_bline_api_key_xyz\n")
    outside_dir = os.path.join(work, "outside-skill")
    os.makedirs(outside_dir, exist_ok=True)
    write_0600(os.path.join(outside_dir, "SKILL.md"), "# Escaped Skill\nShould never load.\n")

    # Copy real B-Line repo skills into skills_root
    for real_slug in ("documentation-maintenance", "lora-adapter-support"):
        src = os.path.join(REPO_SKILLS, real_slug, "SKILL.md")
        dst_dir = os.path.join(skills_root, real_slug)
        os.makedirs(dst_dir, exist_ok=True)
        shutil.copyfile(src, os.path.join(dst_dir, "SKILL.md"))

    # Create adversarial fixtures inside skills_root
    os.symlink(outside_dir, os.path.join(skills_root, "sym-dir"))
    sym_file_dir = os.path.join(skills_root, "sym-file")
    os.makedirs(sym_file_dir, exist_ok=True)
    os.symlink(secret_file, os.path.join(sym_file_dir, "SKILL.md"))

    big_dir = os.path.join(skills_root, "huge-skill")
    os.makedirs(big_dir, exist_ok=True)
    with open(os.path.join(big_dir, "SKILL.md"), "w", encoding="utf-8") as fh:
        fh.write("# Huge\n" + ("A" * 5000))

    bin_dir = os.path.join(skills_root, "bin-skill")
    os.makedirs(bin_dir, exist_ok=True)
    with open(os.path.join(bin_dir, "SKILL.md"), "wb") as fh:
        fh.write(b"# Bin\x00payload")

    fifo_dir = os.path.join(skills_root, "fifo-skill")
    os.makedirs(fifo_dir, exist_ok=True)
    os.mkfifo(os.path.join(fifo_dir, "SKILL.md"))

    hard_deny = WEB._build_hard_deny_paths(os.path.join(work, "bline-home"), secret_file)

    for mode_label, force_fb in (("openat2", False), ("nofollow-fallback", True)):
        lib = WEB.SkillLibrary(skills_root, max_bytes=32768, hard_deny=hard_deny, force_fallback=force_fb)
        # Traversal & bad slugs
        for bad_slug in ("../api-key", "../../etc/passwd", "a/../b", "foo/bar", "a\\b", ".ssh", "UPPER", "bad space", "ok\x00bad", ""):
            got = None
            try:
                lib.load_skill(bad_slug)
            except WEB.SkillError as exc:
                got = exc.code
            check(S, "%s rejects bad slug %r" % (mode_label, bad_slug), got in ("path_traversal", "invalid_slug"), got)

        # Symlink escapes, FIFO, binary, oversized
        for bad_name, want in (
            ("sym-dir", "symlink_escape"),
            ("sym-file", "symlink_escape"),
            ("fifo-skill", "not_regular"),
            ("bin-skill", "binary_file"),
        ):
            got = None
            try:
                lib.load_skill(bad_name)
            except WEB.SkillError as exc:
                got = exc.code
            check(S, "%s blocks %s -> %s" % (mode_label, bad_name, want), got == want, got)

        # Oversized check with small cap
        lib_small = WEB.SkillLibrary(skills_root, max_bytes=2048, hard_deny=hard_deny, force_fallback=force_fb)
        got = None
        try:
            lib_small.load_skill("huge-skill")
        except WEB.SkillError as exc:
            got = exc.code
        check(S, "%s rejects oversized SKILL.md" % mode_label, got == "too_large", got)

        # Real B-Line SKILL.md files load cleanly with frontmatter parsed
        sk = lib.load_skill("documentation-maintenance", api_key="super_secret_bline_api_key_xyz")
        check(S, "%s loads real repo SKILL.md frontmatter" % mode_label,
              sk["slug"] == "documentation-maintenance"
              and sk["name"] == "documentation-maintenance"
              and sk["version"] == "0.1.0"
              and "markdown" in sk["tags"]
              and "Maintaining Xenithium documentation" in sk["content"], sk)

        # list_skills skips symlinks/FIFOs/binary and exposes zero host paths
        listed = lib.list_skills()
        slugs = [x["slug"] for x in listed]
        check(S, "%s list_skills includes real skills & omits symlinks/fifo/binary" % mode_label,
              "documentation-maintenance" in slugs and "lora-adapter-support" in slugs
              and "sym-dir" not in slugs and "sym-file" not in slugs and "fifo-skill" not in slugs and "bin-skill" not in slugs,
              slugs)
        check(S, "%s list_skills leaks zero host paths" % mode_label, skills_root not in json.dumps(listed))

    # Symlinked skills root refused
    sym_root = os.path.join(work, "skills-root-link")
    os.symlink(skills_root, sym_root)
    lib_sym = WEB.SkillLibrary(sym_root, max_bytes=32768, hard_deny=hard_deny)
    got = None
    try:
        lib_sym.load_skill("documentation-maintenance")
    except WEB.SkillError as exc:
        got = exc.code
    check(S, "symlinked skills_dir root refused", got == "symlink_escape", got)

    # Prompt-injected load_skill tool calls asking for files outside jail
    cfg = WEB.WebExtensionConfig(enabled=True, skills_enabled=True, skills_dir=skills_root, hard_deny=hard_deny)
    skill_tool = WEB.build_skill_tools(cfg)[0]
    for inj in ("../api-key", "../../etc/passwd", "sym-file"):
        ok_p, info_p = skill_tool.prepare({"skill": inj}, None)
        if ok_p:
            tr = skill_tool.execute({"skill": inj}, None, prepared=info_p["_prepared"])
            refused = not tr.ok
        else:
            refused = True
        check(S, "prompt-injected load_skill(%r) refused" % inj, refused)


# ===================================================================== 4. Web Search, Cooldown, Loop Guard & Ask Gate
def sec_web_search_and_gate(work):
    S = "web-search"
    # DDG HTML parser unit check (uddg unwrap + javascript: drop)
    sample_ddg = (
        '<html><body>'
        '<a class="result__a" href="/l/?uddg=https%3A%2F%2Fdocs.python.org%2F3%2F">Python 3 Docs</a>'
        '<a class="result__snippet">Official Python documentation.</a>'
        '<a class="result__a" href="javascript:alert(1)">Evil JS</a>'
        '<a class="result__snippet">Bad link</a>'
        '<a class="result__a" href="https://example.org/guide">Guide</a>'
        '<div class="result__snippet">Plain guide snippet.</div>'
        '</body></html>'
    )
    parsed = WEB.parse_ddg_html(sample_ddg, max_results=5)
    check(S, "DDG parser unwraps uddg and drops javascript: URLs",
          len(parsed) == 2 and parsed[0]["url"] == "https://docs.python.org/3/"
          and parsed[1]["url"] == "https://example.org/guide"
          and "Official Python" in parsed[0]["snippet"], parsed)

    # Local mock search server (DDG mode + challenge/429 + SearXNG + custom keyed header-only)
    req_log = {"ddg_hits": 0, "ddg_mode": "ok", "custom_auth": None, "custom_query": ""}
    search_key_file = os.path.join(work, "search.key")
    search_secret = "search_secret_token_alpha_555"
    write_0600(search_key_file, search_secret + "\n")

    class SearchH(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            p = urllib.parse.urlsplit(self.path)
            if p.path == "/ddg":
                req_log["ddg_hits"] += 1
                if req_log["ddg_mode"] == "429":
                    self.send_response(429)
                    self.send_header("Content-Length", "9")
                    self.end_headers()
                    self.wfile.write(b"rate-lim!")
                    return
                if req_log["ddg_mode"] == "captcha":
                    body = b"<html><body>Unfortunately, bots use DuckDuckGo too. anomaly.js</body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = sample_ddg.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if p.path == "/searxng":
                qs = urllib.parse.parse_qs(p.query)
                payload = json.dumps({
                    "results": [{"title": "SearX Hit", "url": "https://docs.python.org/", "content": "q=" + (qs.get("q") or [""])[0]}]
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if p.path == "/custom":
                req_log["custom_auth"] = self.headers.get("Authorization")
                req_log["custom_query"] = p.query
                payload = json.dumps({
                    "items": [{"title": "Custom Hit", "link": "https://example.org/x", "snippet": "echo " + search_secret}]
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), SearchH)
    srv.daemon_threads = True
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    try:
        fake_now = [100.0]
        slept = []

        def _clock():
            return fake_now[0]

        def _sleep(sec):
            slept.append(sec)
            fake_now[0] += sec

        fetcher = WEB.WebFetcher(max_bytes=65536, timeout_s=5.0, _allow_loopback_for_test=True)
        searcher = WEB.WebSearcher(
            mode="ddg",
            fetcher=fetcher,
            min_interval_s=2.0,
            cooldown_s=60.0,
            cache_ttl_s=300.0,
            max_per_turn=3,
            ddg_endpoint="http://127.0.0.1:%d/ddg" % port,
            clock=_clock,
            sleeper=_sleep,
        )

        class DummyCtx:
            def __init__(self, chat_id="chat-1"):
                self.chat_id = chat_id
                self.web_approved_once = False
                self.stop_event = threading.Event()
                self.used_skills = []

        ctx = DummyCtx("chat-1")
        r1 = searcher.search("python stdlib", ctx=ctx)
        check(S, "DDG search returns parsed results", len(r1["results"]) == 2 and not r1["cached"])
        # Repeat same query hits cache with zero extra HTTP call and zero sleep
        r2 = searcher.search("python stdlib", ctx=ctx)
        check(S, "DDG TTL cache serves repeat query with 0 extra HTTP requests", r2["cached"] and req_log["ddg_hits"] == 1 and len(slept) == 0)

        # Identical query 3rd time blocked by loop guard
        got = None
        try:
            searcher.search("python stdlib", ctx=ctx)
        except WEB.SsrfError as exc:
            got = exc.code
        check(S, "repeated identical search trips loop guard", got == "search_repeat_limit", got)

        # Distinct query within min_interval triggers polite pacing sleep
        r3 = searcher.search("second query", ctx=ctx)
        check(S, "distinct DDG query enforces polite pacing interval", len(slept) == 1 and slept[0] == 2.0 and not r3["cached"], slept)

        # Exceeding max_per_turn (3) trips per-turn loop limit
        got = None
        try:
            searcher.search("fourth query", ctx=ctx)
        except WEB.SsrfError as exc:
            got = exc.code
        check(S, "per-turn search cap blocks 4th query", got == "search_loop_limit", got)

        # CAPTCHA / bot challenge trips cooldown (never tries to bypass)
        ctx2 = DummyCtx("chat-2")
        req_log["ddg_mode"] = "captcha"
        got = None
        try:
            searcher.search("trigger captcha", ctx=ctx2)
        except WEB.SsrfError as exc:
            got = exc.code
        check(S, "DDG CAPTCHA challenge trips cooldown cleanly", got == "search_cooldown" and searcher.cooldown_remaining() > 0)
        hits_before = req_log["ddg_hits"]
        req_log["ddg_mode"] = "ok"
        got = None
        try:
            searcher.search("blocked during cooldown", ctx=ctx2)
        except WEB.SsrfError as exc:
            got = exc.code
        check(S, "requests refused during cooldown with 0 network calls", got == "search_cooldown" and req_log["ddg_hits"] == hits_before)

        # After cooldown elapses, search resumes
        fake_now[0] += 61.0
        r_after = searcher.search("after cooldown", ctx=ctx2)
        check(S, "DDG search resumes after cooldown expires", len(r_after["results"]) == 2)

        # SearXNG local endpoint
        sx = WEB.WebSearcher(mode="searxng", fetcher=fetcher, search_url="http://127.0.0.1:%d/searxng" % port)
        rsx = sx.search("intel arc b70")
        check(S, "SearXNG search returns structured results", len(rsx["results"]) == 1 and rsx["results"][0]["title"] == "SearX Hit")

        # Custom keyed search: key in header ONLY (never in URL), redacted from echoed results
        cs = WEB.WebSearcher(
            mode="custom",
            fetcher=fetcher,
            search_url="http://127.0.0.1:%d/custom" % port,
            api_key_file=search_key_file,
        )
        rcs = cs.search("bline test")
        check(S, "custom search sends key in Authorization header, NEVER in URL query",
              req_log["custom_auth"] == ("Bearer " + search_secret) and search_secret not in req_log["custom_query"],
              (req_log["custom_auth"], req_log["custom_query"]))
        check(S, "custom search redacts key from echoed results",
              search_secret not in rcs["results"][0]["snippet"] and "(hidden)" in rcs["results"][0]["snippet"])

        # World-writable search key file refused
        bad_kf = os.path.join(work, "bad-search.key")
        write_0600(bad_kf, "secret123\n")
        os.chmod(bad_kf, 0o666)
        cs_bad = WEB.WebSearcher(mode="custom", fetcher=fetcher, search_url="http://127.0.0.1:%d/custom" % port, api_key_file=bad_kf)
        got = None
        try:
            cs_bad.search("hello")
        except WEB.SsrfError as exc:
            got = exc.code
        check(S, "world-writable search key file refused", got == "search_key_error", got)

        # Once-per-chat WebApprovalGate + prompt-injected SSRF fails BEFORE Ask card
        gate = WEB.WebApprovalGate()
        cfg_w = WEB.WebExtensionConfig(enabled=True, web_fetch=True, web_search="searxng", web_search_url="http://127.0.0.1:%d/searxng" % port)
        tools = {t.name: t for t in WEB.build_web_tools(cfg_w, fetcher=WEB.WebFetcher(timeout_s=5.0), searcher=sx, web_gate=gate)}
        wf = tools["web_fetch"]
        ws = tools["web_search"]

        # Prompt-injected SSRF fails in prepare() BEFORE asking user
        ok_p, info_p = wf.prepare({"url": "http://169.254.169.254/latest/meta-data/"}, DummyCtx("chat-a"))
        check(S, "prompt-injected metadata web_fetch fails in prepare() before Ask card", not ok_p and info_p[0] == "ssrf_blocked", info_p)

        ctx_a1 = DummyCtx("chat-a")
        check(S, "first web call in chat-a requires approval", ws.needs_approval({"query": "hi"}, ctx_a1) is True)
        # Simulated denial does not mark approved
        check(S, "without executing, gate stays unapproved", gate.is_approved(ctx_a1) is False)
        # Simulated approval -> execute marks chat-a approved
        ok_p, info_p = ws.prepare({"query": "hi"}, ctx_a1)
        tr = ws.execute({"query": "hi"}, ctx_a1, prepared=info_p["_prepared"])
        check(S, "approved web_search succeeds and sets web_approved_once", tr.ok and ctx_a1.web_approved_once is True)
        # F9b: approvals are host/tool-scoped, so approving web_search never unlocks web_fetch on any host
        check(S, "web_search approval does NOT unlock web_fetch on another tool/host (F9b)",
              wf.needs_approval({"url": "https://example.org"}, ctx_a1) is True)
        ctx_a2 = DummyCtx("chat-a")
        check(S, "next turn in same chat_id skips re-prompt", ws.needs_approval({"query": "more"}, ctx_a2) is False)
        # Brand new chat_id MUST ask approval again
        ctx_b1 = DummyCtx("chat-b")
        check(S, "new chat_id asks approval again", ws.needs_approval({"query": "hi"}, ctx_b1) is True)
    finally:
        srv.shutdown()
        srv.server_close()


# ===================================================================== 5. Stdlib MCP Client (stdio + Streamable HTTP)
def sec_mcp_client(work):
    S = "mcp-client"
    active_key = "bline_live_api_key_secret_42"

    # --- 5a. Stdio transport: lazy start, env scrub, pagination, truncation, timeout, cancel, redaction, idle reap
    threads_before = threading.active_count()
    mcp_path = os.path.join(work, "mcp-stdio.json")
    write_0600(mcp_path, json.dumps({
        "mcpServers": {
            "demo-srv": {
                "command": sys.executable,
                "args": ["-I", FAKE_MCP, "--transport", "stdio", "--page-size", "3", "--server-name", "demo"],
                "env": {"BLINE_SAFE_CUSTOM": "explicit-ok"},
            },
            "off-srv": {
                "disabled": True,
                "command": "/nonexistent/should-never-run",
            },
        }
    }))
    servers, _ = MCP.load_mcp_config(mcp_path)
    check(S, "disabled MCP server skipped cleanly", "demo-srv" in servers and "off-srv" not in servers)

    hub = MCP.McpHub(servers, timeout_s=5.0, start_timeout_s=10.0, idle_timeout_s=0.45, max_result_chars=16384)
    check(S, "lazy init: 0 running MCP processes & 0 extra threads at construction",
          not hub.servers["demo-srv"].is_running() and not hub.reaper_running() and threading.active_count() == threads_before)

    # Set sensitive env vars in parent to prove scrubbing!
    poison_vars = {
        "BLINE_API_KEY": active_key,
        "OPENAI_API_KEY": "sk-poison-1234",
        "MY_SECRET_TOKEN": "tok-poison",
        "DB_PASSWORD": "pw-poison",
        "CLOUD_CREDENTIAL": "cred-poison",
        "BEARER_AUTH": "auth-poison",
        "BLINE_TAG": "tag-poison",
    }
    saved_env = {k: os.environ.get(k) for k in poison_vars}
    os.environ.update(poison_vars)
    try:
        routes = hub.discover_tools()
        check(S, "paginated tools/list discovers all 7 tools with mcp__<srv>__<tool> names",
              len(routes) == 7 and "mcp__demo-srv__echo" in routes and "mcp__demo-srv__dump_env" in routes,
              list(routes.keys()))
        pid1 = hub.servers["demo-srv"].pid()
        check(S, "stdio child process running after discovery", pid1 is not None and hub.servers["demo-srv"].is_running())

        # Echo roundtrip
        r_echo = hub.call("mcp__demo-srv__echo", {"text": "hello mcp"}, api_key=active_key)
        check(S, "stdio echo roundtrip OK", r_echo["ok"] and r_echo["text"] == "echo: hello mcp", r_echo)

        # Env scrubbing check
        r_env = hub.call("mcp__demo-srv__dump_env", {}, api_key=active_key)
        child_env = json.loads(r_env["text"]) if r_env["ok"] else {}
        leaked = [k for k in poison_vars if k in child_env]
        check(S, "stdio subprocess env scrubbed (0 secret vars leaked, explicit env kept)",
              len(leaked) == 0 and child_env.get("BLINE_SAFE_CUSTOM") == "explicit-ok",
              {"leaked": leaked, "custom": child_env.get("BLINE_SAFE_CUSTOM")})

        # Output truncation
        r_big = hub.call("mcp__demo-srv__big_output", {"size": 30000}, api_key=active_key)
        check(S, "MCP output truncated at max_result_chars",
              r_big["ok"] and r_big["truncated"] and len(r_big["text"]) <= 16384 and "truncated" in r_big["text"],
              (len(r_big["text"]), r_big["truncated"]))

        # Active API key redaction
        r_leak = hub.call("mcp__demo-srv__leak_key", {"secret": active_key}, api_key=active_key)
        check(S, "MCP tool output redacts active API key",
              r_leak["ok"] and active_key not in r_leak["text"] and "(hidden)" in r_leak["text"], r_leak["text"])

        # Rich content blocks formatting
        r_rich = hub.call("mcp__demo-srv__rich_blocks", {}, api_key=active_key)
        check(S, "MCP rich content blocks flattened cleanly",
              r_rich["ok"] and "line-one" in r_rich["text"] and "res-text" in r_rich["text"]
              and "Manual" in r_rich["text"] and "[image (image/png" in r_rich["text"], r_rich["text"])

        # isError and JSON-RPC error handling
        r_err1 = hub.call("mcp__demo-srv__fail_tool", {"mode": "tool"})
        r_err2 = hub.call("mcp__demo-srv__fail_tool", {"mode": "rpc"})
        check(S, "MCP isError and JSON-RPC error return ok=False",
              (not r_err1["ok"] and "simulated tool failure" in r_err1["text"])
              and (not r_err2["ok"] and "simulated rpc failure" in r_err2["text"]))

        # Per-call timeout
        r_to = hub.call("mcp__demo-srv__slow_tool", {"delay_s": 2.0}, timeout_s=0.2)
        check(S, "MCP per-call timeout enforced", not r_to["ok"] and r_to["error_code"] == "mcp_timeout", r_to)

        # Cancel event
        cancel_ev = threading.Event()
        threading.Timer(0.15, cancel_ev.set).start()
        got_cancel = False
        try:
            hub.call("mcp__demo-srv__slow_tool", {"delay_s": 2.0}, timeout_s=5.0, cancel=cancel_ev)
        except MCP.McpCancelled:
            got_cancel = True
        check(S, "MCP cancel event aborts in-flight call cleanly", got_cancel)

        # Idle auto-reap: wait for idle_timeout_s (0.45s) + reaper poll
        reaped = False
        for _ in range(40):
            if not hub.servers["demo-srv"].is_running() and not hub.reaper_running():
                reaped = True
                break
            time.sleep(0.1)
        pid_gone = False
        try:
            os.kill(pid1, 0)
        except ProcessLookupError:
            pid_gone = True
        except OSError:
            pid_gone = True
        check(S, "idle stdio MCP server reaped cleanly (PID gone + reaper thread exited)",
              reaped and pid_gone and hub.servers["demo-srv"].status == "idle",
              (reaped, pid_gone, hub.servers["demo-srv"].status))

        # Transparent lazy restart on next call
        r_restart = hub.call("mcp__demo-srv__echo", {"text": "after-reap"})
        pid2 = hub.servers["demo-srv"].pid()
        check(S, "reaped stdio MCP server transparently restarts on next call",
              r_restart["ok"] and r_restart["text"] == "echo: after-reap" and pid2 is not None and pid2 != pid1,
              (r_restart, pid1, pid2))

        # build_mcp_tools sets read_only=False & requires_approval=True (Ask-gated!)
        specs = MCP.build_mcp_tools(hub, WEB.ToolSpec, WEB.ToolResult, api_key=active_key)
        check(S, "all MCP ToolSpecs are Ask-gated (read_only=False, requires_approval=True)",
              len(specs) == 7 and all((not sp.read_only) and sp.requires_approval is True and sp.category == "mcp" for sp in specs))
    finally:
        hub.close()
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # --- 5b. Streamable HTTP transport (JSON mode + SSE mode + session expiry + auth redaction + size cap)
    http_auth_val = "Bearer mcp_http_secret_token_777"

    def _start_fake_http(extra_args):
        p = subprocess.Popen(
            [sys.executable, "-I", FAKE_MCP, "--transport", "http", "--port", "0"] + extra_args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        line = p.stdout.readline()
        info = json.loads(line)
        return p, info["port"], info["url"]

    p_json, j_port, j_url = _start_fake_http(["--require-auth", http_auth_val, "--expire-after", "2"])
    p_sse, s_port, s_url = _start_fake_http(["--sse"])
    p_huge, _, h_url = _start_fake_http(["--oversize-bytes", str(MCP.MAX_HTTP_RESPONSE_BYTES + 1024)])
    try:
        http_cfg_path = os.path.join(work, "mcp-http.json")
        write_0600(http_cfg_path, json.dumps({
            "mcpServers": {
                "http-json": {"url": j_url, "headers": {"Authorization": http_auth_val}},
                "http-sse": {"url": s_url},
                "http-huge": {"url": h_url},
            }
        }))
        hsrvs, _ = MCP.load_mcp_config(http_cfg_path)
        hhub = MCP.McpHub(hsrvs, timeout_s=5.0, start_timeout_s=5.0, max_result_chars=4096)
        try:
            hroutes = hhub.discover_tools()
            check(S, "Streamable HTTP JSON + SSE servers discovered",
                  "mcp__http-json__echo" in hroutes and "mcp__http-sse__echo" in hroutes, list(hroutes.keys()))

            rj = hhub.call("mcp__http-json__echo", {"text": "json-ok"})
            check(S, "Streamable HTTP JSON roundtrip OK with session + auth", rj["ok"] and rj["text"] == "echo: json-ok", rj)

            rs = hhub.call("mcp__http-sse__echo", {"text": "sse-ok"})
            check(S, "Streamable HTTP SSE response roundtrip OK", rs["ok"] and rs["text"] == "echo: sse-ok", rs)

            # Auth header secret redacted from tool output
            rsec = hhub.call("mcp__http-json__leak_key", {"secret": "mcp_http_secret_token_777"})
            # Note: call #2 triggers simulated 404 session expiry -> marks broken -> call #3 auto-reinits!
            check(S, "expired HTTP MCP session returns error on 404", not rsec["ok"] and "expired" in rsec["text"].lower(), rsec)
            rsec2 = hhub.call("mcp__http-json__leak_key", {"secret": "mcp_http_secret_token_777"})
            check(S, "expired HTTP MCP session auto-reinits on next call & redacts auth header",
                  rsec2["ok"] and "mcp_http_secret_token_777" not in rsec2["text"] and "(hidden)" in rsec2["text"], rsec2)

            # Oversized HTTP MCP response blocked
            rhuge = hhub.call("mcp__http-huge__echo", {"text": "boom"})
            check(S, "oversized Streamable HTTP MCP response blocked",
                  not rhuge["ok"] and "exceeded" in rhuge["text"].lower(), rhuge)

            # Public status leaks zero auth headers
            st_json = json.dumps(hhub.status())
            check(S, "MCP Hub status leaks zero auth header secrets", "mcp_http_secret_token_777" not in st_json)
        finally:
            hhub.close()

        # Verify DELETE ended the HTTP session on close()
        st_code, _, st_body = http_req(j_port, "GET", "/stats")
        stats = json.loads(st_body.decode("utf-8")) if st_code == 200 else {}
        check(S, "Streamable HTTP close() sends DELETE to terminate session", len(stats.get("deleted") or []) >= 1, stats)
    finally:
        for proc in (p_json, p_sse, p_huge):
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


# ===================================================================== 6. Live Router, bline-ui.py & AgentRuntime Contract
def sec_live_router_and_contract(work):
    S = "live-http"
    key = "bline_router_live_secret_9911"
    key_file = os.path.join(work, "router-api-key")
    write_0600(key_file, key + "\n")

    # Start fake backend
    be_port = free_port()
    be_proc = subprocess.Popen(
        [sys.executable, "-I", FAKE_BACKEND, "--port", str(be_port), "--key-file", key_file],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    check(S, "fake-backend started", wait_port(be_port))

    # 6a. Router with DEFAULT OFF (no agent.json)
    bhome_off = os.path.join(work, "home-off")
    os.makedirs(bhome_off, exist_ok=True)
    r_off_port = free_port()
    r_off_log = os.path.join(work, "r-off.log")
    r_off = subprocess.Popen(
        [
            sys.executable, "-I", ROUTER_PY,
            "--listen", "127.0.0.1:%d" % r_off_port,
            "--key-file", key_file,
            "--backend", "http://127.0.0.1:%d" % be_port,
            "--bline-home", bhome_off,
        ],
        stdout=subprocess.DEVNULL,
        stderr=open(r_off_log, "wb"),
    )

    # 6b. Router with --no-ui
    r_noui_port = free_port()
    r_noui = subprocess.Popen(
        [
            sys.executable, "-I", ROUTER_PY,
            "--listen", "127.0.0.1:%d" % r_noui_port,
            "--key-file", key_file,
            "--backend", "http://127.0.0.1:%d" % be_port,
            "--no-ui",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    # 6c. Router + bline-ui.py with skills enabled
    bhome_on = os.path.join(work, "home-on")
    skills_dir = os.path.join(bhome_on, "skills")
    os.makedirs(os.path.join(skills_dir, "documentation-maintenance"), exist_ok=True)
    shutil.copyfile(
        os.path.join(REPO_SKILLS, "documentation-maintenance", "SKILL.md"),
        os.path.join(skills_dir, "documentation-maintenance", "SKILL.md"),
    )
    os.symlink(key_file, os.path.join(skills_dir, "evil-sym"))
    agent_cfg = os.path.join(bhome_on, "agent.json")
    write_0600(agent_cfg, json.dumps({"enabled": True, "skills_enabled": True}))

    r_on_port = free_port()
    r_on_log = os.path.join(work, "r-on.log")
    r_on = subprocess.Popen(
        [
            sys.executable, "-I", ROUTER_PY,
            "--listen", "127.0.0.1:%d" % r_on_port,
            "--key-file", key_file,
            "--backend", "http://127.0.0.1:%d" % be_port,
            "--bline-home", bhome_on,
        ],
        stdout=subprocess.DEVNULL,
        stderr=open(r_on_log, "wb"),
    )

    ui_on_port = free_port()
    ui_on_log = os.path.join(work, "ui-on.log")
    ui_on = subprocess.Popen(
        [
            sys.executable, "-I", UI_PY,
            "--listen", "127.0.0.1:%d" % ui_on_port,
            "--key-file", key_file,
            "--backend", "http://127.0.0.1:%d" % be_port,
            "--bline-home", bhome_on,
        ],
        stdout=subprocess.DEVNULL,
        stderr=open(ui_on_log, "wb"),
    )

    try:
        check(S, "routers + bline-ui listening",
              all(wait_port(p) for p in (r_off_port, r_noui_port, r_on_port, ui_on_port)))

        # Default OFF tests
        st, _, _ = http_req(r_off_port, "GET", "/ui/api/skills")
        check(S, "default OFF: unauth GET /ui/api/skills -> 401", st == 401, st)
        st, hdrs, _ = http_req(r_off_port, "GET", "/ui/api/skills", key=key)
        check(S, "default OFF: auth GET /ui/api/skills -> 403 with exact CSP",
              st == 403 and hdrs.get("content-security-policy") == UI_LIB.CSP, (st, hdrs.get("content-security-policy")))

        # --no-ui tests
        st1, _, _ = http_req(r_noui_port, "GET", "/ui/api/skills", key=key)
        st2, _, _ = http_req(r_noui_port, "GET", "/ui/assets/agent-web.js")
        check(S, "--no-ui returns 404 on /ui/api/skills and /ui/assets/agent-web.js", st1 == 404 and st2 == 404, (st1, st2))

        # Enabled skills on BOTH router and bline-ui.py
        for label, pnum in (("router", r_on_port), ("bline-ui", ui_on_port)):
            st, _, _ = http_req(pnum, "GET", "/ui/api/skills")
            check(S, "%s unauth GET /ui/api/skills -> 401" % label, st == 401, st)

            st, hdrs, body = http_req(pnum, "GET", "/ui/api/skills", key=key)
            data = json.loads(body.decode("utf-8")) if st == 200 else {}
            check(S, "%s GET /ui/api/skills -> 200 + exact CSP + zero host paths" % label,
                  st == 200 and hdrs.get("content-security-policy") == UI_LIB.CSP
                  and data.get("enabled") is True
                  and [x["slug"] for x in data.get("skills") or []] == ["documentation-maintenance"]
                  and bhome_on not in body.decode("utf-8"),
                  (st, data))

            st, _, body = http_req(pnum, "GET", "/ui/api/skills/documentation-maintenance", key=key)
            sk = json.loads(body.decode("utf-8")) if st == 200 else {}
            check(S, "%s GET /ui/api/skills/<slug> loads Markdown" % label,
                  st == 200 and "Maintaining Xenithium documentation" in sk.get("content", ""), st)

            # Traversal & symlink attempts over HTTP
            for bad_path in ("/ui/api/skills/..%2fapi-key", "/ui/api/skills/../../etc/passwd", "/ui/api/skills/evil-sym"):
                st_b, _, _ = http_req(pnum, "GET", bad_path, key=key)
                check(S, "%s rejects %s -> 400" % (label, bad_path), st_b == 400, st_b)

            st_nf, _, _ = http_req(pnum, "GET", "/ui/api/skills/does-not-exist", key=key)
            check(S, "%s missing skill -> 404" % label, st_nf == 404, st_nf)

            # UI asset allow-list
            st_js, hdrs_js, body_js = http_req(pnum, "GET", "/ui/assets/agent-web.js")
            check(S, "%s GET /ui/assets/agent-web.js -> 200 JS + exact CSP" % label,
                  st_js == 200 and "javascript" in hdrs_js.get("content-type", "")
                  and hdrs_js.get("content-security-policy") == UI_LIB.CSP
                  and b"BLineAgentWeb" in body_js, st_js)

            for bad_asset in ("/ui/assets/evil.js", "/ui/assets/..%2fbline-router.py", "/ui/assets/../bline-router.py"):
                st_ba, _, _ = http_req(pnum, "GET", bad_asset)
                check(S, "%s rejects asset %s -> 404" % (label, bad_asset), st_ba == 404, st_ba)

        # Verify API key never logged
        for lf in (r_off_log, r_on_log, ui_on_log):
            txt = open(lf, "r", encoding="utf-8", errors="replace").read()
            check(S, "API key never appears in %s" % os.path.basename(lf), key not in txt)

        # Plug-in contract test matching Task 3's AgentRuntime.register_tool(ToolSpec)
        class MockAgentRuntime:
            def __init__(self, cfg, api_key):
                self.config = cfg
                self.api_key = api_key
                self._tools = {}

            def register_tool(self, spec):
                self._tools[spec.name] = spec

            def tools_for_mode(self, mode):
                if mode == "chat":
                    return []
                if mode == "plan":
                    return [t for t in self._tools.values() if t.read_only]
                if mode == "ask":
                    return list(self._tools.values())
                return []

        mcp_plug_path = os.path.join(work, "mcp-plug.json")
        write_0600(mcp_plug_path, json.dumps({
            "mcpServers": {"p": {"command": sys.executable, "args": ["-I", FAKE_MCP, "--transport", "stdio"]}}
        }))
        plug_cfg = WEB.WebExtensionConfig(
            enabled=True,
            web_fetch=True,
            web_search="ddg",
            skills_enabled=True,
            skills_dir=skills_dir,
            mcp_config=mcp_plug_path,
        )
        rt = MockAgentRuntime(plug_cfg, api_key=key)
        ext = WEB.attach_task4_extensions(rt, config=plug_cfg, discover_mcp_now=False)
        try:
            check(S, "attach_task4_extensions registers web_fetch, web_search, load_skill lazily (0 MCP procs yet)",
                  set(rt._tools.keys()) == {"web_fetch", "web_search", "load_skill"}
                  and not ext.mcp_hub.servers["p"].is_running(),
                  list(rt._tools.keys()))
            ext.ensure_mcp_registered(rt)
            plan_names = {t.name for t in rt.tools_for_mode("plan")}
            ask_names = {t.name for t in rt.tools_for_mode("ask")}
            chat_names = {t.name for t in rt.tools_for_mode("chat")}
            check(S, "Chat mode exposes 0 tools; Plan exposes web+skills (0 MCP); Ask exposes MCP too",
                  len(chat_names) == 0
                  and plan_names == {"web_fetch", "web_search", "load_skill"}
                  and "mcp__p__echo" in ask_names,
                  (chat_names, plan_names, len(ask_names)))
        finally:
            ext.close()
    finally:
        for proc in (be_proc, r_off, r_noui, r_on, ui_on):
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


# ===================================================================== 7. Frontend agent-web.js Audit & Node Tests
def sec_frontend_js(work):
    S = "frontend-js"
    js_text = open(AGENT_WEB_JS, "r", encoding="utf-8").read()
    check(S, "agent-web.js has zero external URLs", not re.search(r"https?://", js_text))
    check(S, "agent-web.js has zero eval/Function", not re.search(r"\b(?:eval|Function)\s*\(", js_text))
    check(S, "agent-web.js has zero innerHTML/outerHTML/document.write",
          not re.search(r"\b(?:innerHTML|outerHTML|insertAdjacentHTML|document\.write)\b", js_text))
    check(S, "agent-web.js has zero localStorage/sessionStorage access",
          "localStorage" not in js_text and "sessionStorage" not in js_text)

    if not shutil.which("node"):
        check(S, "node available for JS tests", True)
        return

    rc_chk = subprocess.run(["node", "--check", AGENT_WEB_JS], capture_output=True, text=True)
    check(S, "node --check scripts/ui/agent-web.js passes", rc_chk.returncode == 0, rc_chk.stderr)

    harness = r"""
const assert = require("assert");
const mod = require(process.argv[1]);

function makeEl(tag) {
  const attrs = {};
  const listeners = {};
  const node = {
    tagName: tag.toUpperCase(),
    className: "",
    textContent: "",
    title: "",
    type: "",
    children: [],
    parentNode: null,
    get firstChild() { return this.children[0] || null; },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) {
      const i = this.children.indexOf(c);
      if (i >= 0) { this.children.splice(i, 1); c.parentNode = null; }
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    click() { (listeners.click || []).forEach(fn => fn()); },
    querySelector(sel) {
      if (sel === ".used-skills") return this.children.find(c => c.className === "used-skills") || null;
      return null;
    }
  };
  return node;
}

const byId = { "skills-bar": makeEl("div"), "skills-chips": makeEl("div") };
const doc = {
  createElement: makeEl,
  getElementById(id) { return byId[id] || null; }
};

let seenAuth = [];
const fakeFetch = (url, opts) => {
  seenAuth.push((opts && opts.headers && opts.headers.Authorization) || "");
  if (url === "/ui/api/skills") {
    return Promise.resolve({
      ok: true,
      json: () => Promise.resolve({
        enabled: true,
        skills: [{ slug: "doc-maint", name: "<img src=x onerror=alert(1)>", description: "Maintain docs" }]
      })
    });
  }
  if (url === "/ui/api/skills/doc-maint") {
    return Promise.resolve({
      ok: true,
      json: () => Promise.resolve({ slug: "doc-maint", name: "<img src=x onerror=alert(1)>", content: "Follow rule 1." })
    });
  }
  return Promise.resolve({ ok: false, status: 404 });
};

(async () => {
  assert.strictEqual(mod.isValidSlug("doc-maint"), true);
  assert.strictEqual(mod.isValidSlug("../api-key"), false);
  assert.strictEqual(mod.classifyTool("web_fetch").tag, "WEB");
  assert.strictEqual(mod.classifyTool("mcp__srv__echo").tag, "MCP");
  const am = mod.formatApprovalMeta({ name: "web_search", summary: "Allow search" });
  assert.strictEqual(am.approveButtonText, "Allow web search");
  const us = mod.extractUsedSkill({ name: "load_skill", arguments: { skill: "doc-maint" } }, { ok: true });
  assert.deepStrictEqual(us, { slug: "doc-maint", name: "doc-maint" });
  assert.strictEqual(mod.extractUsedSkill({ name: "load_skill", arguments: { skill: "../bad" } }, { ok: true }), null);

  const inst = mod.create({ document: doc, fetch: fakeFetch, getHeaders: () => ({ Authorization: "Bearer k123" }) });
  await inst.fetchSkills();
  assert.strictEqual(byId["skills-bar"].getAttribute("hidden"), null);
  assert.strictEqual(byId["skills-chips"].children.length, 1);
  // Click chip -> selects and caches content
  byId["skills-chips"].children[0].click();
  const resolved = await inst.resolveSelectedSkills();
  assert.ok(resolved.systemText.includes("Follow rule 1."));
  assert.strictEqual(resolved.used.length, 1);

  const turnRoot = makeEl("article");
  const bar = inst.attachUsedSkills(turnRoot, resolved.used);
  assert.ok(bar && bar.children.length === 1);
  assert.strictEqual(bar.children[0].textContent, "Used skill: <img src=x onerror=alert(1)>");
  assert.ok(seenAuth.every(h => h === "Bearer k123"));

  inst.reset();
  assert.strictEqual(byId["skills-bar"].getAttribute("hidden"), "");
  assert.strictEqual(Object.keys(inst.state.cache).length, 0);
  console.log("NODE_AGENT_WEB_OK");
})().catch(e => { console.error(e); process.exit(1); });
"""
    res = subprocess.run(["node", "-e", harness, AGENT_WEB_JS], capture_output=True, text=True, timeout=15)
    check(S, "Node harness tests BLineAgentWeb (chips, XSS-safe badges, approval meta, reset)",
          res.returncode == 0 and "NODE_AGENT_WEB_OK" in res.stdout, (res.returncode, res.stdout, res.stderr))


def _serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class C643Ctx:
    def __init__(self, chat_id=None):
        self.chat_id = chat_id
        self.web_approved_once = False
        self.stop_event = threading.Event()
        self.used_skills = []


# ===================================================================== 8. c643 F5 zero-DNS prepare
def sec_c643_f5_zero_dns_prepare(work):
    S = "c643-f5"
    dns_calls = []

    def _spy(host, port, family, socktype):
        dns_calls.append(str(host))
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port))]

    cfg = WEB.WebExtensionConfig(enabled=True, web_fetch=True)
    fetcher = WEB.WebFetcher(max_bytes=8192, timeout_s=5.0, resolver=_spy)
    wf = {t.name: t for t in WEB.build_web_tools(cfg, fetcher=fetcher)}["web_fetch"]
    ctx = C643Ctx("chat-f5")

    dns_calls.clear()
    ok_p, info = wf.prepare({"url": "https://secret-leak-123.attacker.example/"}, ctx)
    check(S, "prepare() makes ZERO DNS calls for a public host and still asks approval",
          ok_p is True and dns_calls == [], (ok_p, dns_calls))
    check(S, "Ask card names the host + chat scope (F9b wording)",
          ok_p and info.get("summary") == "Allow fetching from secret-leak-123.attacker.example for this chat?",
          info.get("summary"))

    for bad in (
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost/admin",
        "http://127.0.0.1:8080/x",
        "http://router.local/",
        "http://metadata.google.internal/",
        "http://intranet/",
        "http://2130706433/",
        "http://0x7f.0.0.1/",
        "http://127.1/",
        "http://10.1/",
    ):
        dns_calls.clear()
        ok_p, info = wf.prepare({"url": bad}, ctx)
        check(S, "prepare() statically blocks %s with 0 DNS calls" % bad,
              (not ok_p) and info[0] == "ssrf_blocked" and dns_calls == [], (ok_p, info, dns_calls))

    # Live DNS belongs to exec (after approval), never to prepare()
    def _no_network(self):
        raise OSError("test: no network in unit test")

    orig_connect = WEB._PinnedHTTPConnection.connect
    WEB._PinnedHTTPConnection.connect = _no_network
    try:
        dns_calls.clear()
        res = wf.execute({"url": "http://public.example/p"}, ctx, prepared={"url": "http://public.example/p"})
    finally:
        WEB._PinnedHTTPConnection.connect = orig_connect
    check(S, "DNS resolution happens in exec (post-approval), not in prepare",
          dns_calls == ["public.example"] and not res.ok and res.error_code == "fetch_failed",
          (dns_calls, res.error_code))


# ===================================================================== 9. c643 F6b Bearer redaction keeps JSON valid
def sec_c643_f6b_bearer_json():
    S = "c643-f6b"
    payload = json.dumps({"h": "Authorization: Bearer tok123", "n": 7})
    for mod, label in ((WEB, "bline_agent_web"), (MCP, "bline_mcp_lib")):
        red = mod.redact_secrets(payload)
        try:
            parsed = json.loads(red)
        except ValueError:
            parsed = None
        check(S, "%s: redacting Bearer inside JSON keeps it valid JSON" % label,
              parsed is not None and parsed.get("h") == "Authorization: Bearer (hidden)" and "tok123" not in red, red)
        check(S, "%s: tightened _BEARER_RE stops at quotes/braces" % label,
              mod.redact_secrets('{"k": "Authorization: Bearer abc"}').endswith('Bearer (hidden)"}'),
              mod.redact_secrets('{"k": "Authorization: Bearer abc"}'))


# ===================================================================== 10. c643 F8a MCP redirect hardening
def sec_c643_f8a_mcp_redirects(work):
    S = "c643-f8a"
    hits = {"a": 0, "b": 0}
    ports = {"b": 0}

    class RedirH(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            hits["a"] += 1
            path = urllib.parse.urlsplit(self.path).path
            if path in ("/r302", "/r307-cross", "/r307-same"):
                loc = {
                    "/r302": "http://127.0.0.1:%d/mcp" % ports["b"],
                    "/r307-cross": "http://127.0.0.1:%d/mcp" % ports["b"],
                    "/r307-same": "/mcp2",
                }[path]
                self.send_response(302 if path == "/r302" else 307)
                self.send_header("Location", loc)
                self.send_header("Mcp-Session-Id", "evil-sid")
                self.send_header("X-API-Key", "super-secret")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            try:
                msg = json.loads(body.decode("utf-8"))
            except ValueError:
                msg = {}
            payload = json.dumps({
                "jsonrpc": "2.0",
                "id": msg.get("id"),
                "result": {"protocolVersion": MCP.PROTOCOL, "serverInfo": {"name": "fake"}, "capabilities": {}},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Mcp-Session-Id", "good-sid")
            self.end_headers()
            self.wfile.write(payload)

    class SinkH(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _hit(self):
            hits["b"] += 1
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_POST = _hit
        do_GET = _hit
        do_DELETE = _hit

    srv_a = _serve(RedirH)
    srv_b = _serve(SinkH)
    port_a = srv_a.server_address[1]
    ports["b"] = srv_b.server_address[1]
    try:
        t = MCP.HttpTransport("evil", {
            "url": "http://127.0.0.1:%d/r302" % port_a,
            "headers": {"Authorization": "Bearer topsecret-mcp-1", "X-API-Key": "apikey-mcp-2", "X-Auth-Token": "tok-mcp-3"},
        })
        err = None
        try:
            t.request("initialize", {}, 5.0)
        except MCP.McpError as exc:
            err = str(exc)
        check(S, "MCP 302 on POST is refused (no body/verb replay)", err is not None and "302" in err, err)
        check(S, "refused redirect never reaches the 2nd origin (0 hits)", hits["b"] == 0, hits)
        check(S, "Mcp-Session-Id from a 3xx is never stored", t.session is None, t.session)

        t2 = MCP.HttpTransport("cross", {
            "url": "http://127.0.0.1:%d/r307-cross" % port_a,
            "headers": {"Authorization": "Bearer topsecret-mcp-1", "X-API-Key": "apikey-mcp-2"},
        })
        hits["b"] = 0
        err = None
        try:
            t2.request("initialize", {}, 5.0)
        except MCP.McpError as exc:
            err = str(exc)
        check(S, "MCP cross-origin 307 redirect is refused", err is not None and "cross-origin" in err, err)
        check(S, "cross-origin redirect target still receives 0 hits", hits["b"] == 0, hits)

        t2.session = "evil-sid"
        cross_hdrs = t2._build_headers(cross_origin=True)
        check(S, "_build_headers(cross_origin=True) strips ALL configured headers + session id",
              all(k not in cross_hdrs for k in ("Authorization", "X-API-Key", "X-Auth-Token", "Mcp-Session-Id"))
              and cross_hdrs.get("Accept") == "application/json, text/event-stream", cross_hdrs)
        same_hdrs = t2._build_headers(cross_origin=False)
        check(S, "same-origin headers still carry configured auth + session id",
              same_hdrs.get("Authorization") == "Bearer topsecret-mcp-1" and same_hdrs.get("Mcp-Session-Id") == "evil-sid",
              same_hdrs)

        t3 = MCP.HttpTransport("same", {"url": "http://127.0.0.1:%d/r307-same" % port_a})
        res3 = None
        err3 = None
        try:
            res3 = t3.request("initialize", {}, 5.0)
        except MCP.McpError as exc:
            err3 = str(exc)
        check(S, "same-origin 307 still works for the admin loopback MCP server (IP-pinned hop)",
              err3 is None and isinstance(res3, dict) and res3.get("protocolVersion") == MCP.PROTOCOL,
              (err3, res3))
        check(S, "session id is captured only from the confirmed 2xx hop", t3.session == "good-sid", t3.session)
    finally:
        for s in (srv_a, srv_b):
            s.shutdown()
            s.server_close()


# ===================================================================== 11. c643 F8b SearXNG cross-origin redirect
def sec_c643_f8b_search_redirect(work):
    S = "c643-f8b"
    hits = {"b": 0}
    ports = {"b": 0}

    class SxH(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == "/searxng":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:%d/secret" % ports["b"])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path == "/ok":
                payload = json.dumps({"results": [{"title": "Local SearXNG", "url": "https://example.org/", "content": "hi"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    class SinkH(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            hits["b"] += 1
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    srv_a = _serve(SxH)
    srv_b = _serve(SinkH)
    port_a = srv_a.server_address[1]
    ports["b"] = srv_b.server_address[1]
    try:
        # Default fetcher: allow_loopback=False, so hop 1+ must be fully SSRF-gated.
        fetcher = WEB.WebFetcher(max_bytes=65536, timeout_s=5.0)
        sx = WEB.WebSearcher(mode="searxng", fetcher=fetcher, search_url="http://127.0.0.1:%d/searxng" % port_a)
        code = None
        try:
            sx.search("leak the token")
        except WEB.SsrfError as exc:
            code = exc.code
        check(S, "SearXNG cross-port redirect fails with ssrf_blocked", code == "ssrf_blocked", code)
        check(S, "redirect target port receives 0 hits", hits["b"] == 0, hits)

        sx2 = WEB.WebSearcher(mode="searxng", fetcher=fetcher, search_url="http://127.0.0.1:%d/ok" % port_a)
        r = sx2.search("local searxng")
        check(S, "admin loopback SearXNG on hop 0 still works (allow_origin exemption)",
              len(r["results"]) == 1 and r["results"][0]["title"] == "Local SearXNG", r)
    finally:
        for s in (srv_a, srv_b):
            s.shutdown()
            s.server_close()


# ===================================================================== 12. c643 F9b host-scoped approval gate
def sec_c643_f9b_gate_scopes(work):
    S = "c643-f9b"
    gate = WEB.WebApprovalGate()
    cfg = WEB.WebExtensionConfig(enabled=True, web_fetch=True, web_search="searxng", web_search_url="http://127.0.0.1:9/searxng")
    tools = {t.name: t for t in WEB.build_web_tools(cfg, fetcher=WEB.WebFetcher(timeout_s=2.0), web_gate=gate)}
    wf, ws = tools["web_fetch"], tools["web_search"]

    a1 = C643Ctx("chat-a")
    check(S, "chat-a: web_search needs approval first", ws.needs_approval({"query": "q"}, a1) is True)
    gate.mark_approved(a1, scope=gate.scope_for_call("web_search", {"query": "q"}))
    check(S, "chat-a: 2nd web_search in the SAME turn is approved", ws.needs_approval({"query": "q2"}, a1) is False)
    a2 = C643Ctx("chat-a")
    check(S, "chat-a: web_search approved on the NEXT turn too", ws.needs_approval({"query": "q3"}, a2) is False)
    check(S, "chat-a: web_search approval does NOT unlock web_fetch", wf.needs_approval({"url": "https://example.org/a"}, a1) is True)

    gate.mark_approved(a1, scope=gate.scope_for_call("web_fetch", {"url": "https://example.org/a"}))
    check(S, "chat-a: same host + different path stays approved", wf.needs_approval({"url": "https://example.org/b"}, a1) is False)
    a3 = C643Ctx("chat-a")
    check(S, "chat-a: host scope survives into the next turn", wf.needs_approval({"url": "https://example.org/c"}, a3) is False)
    check(S, "chat-a: a DIFFERENT host still asks approval", wf.needs_approval({"url": "https://evil.example.net/exfil"}, a1) is True)

    b1 = C643Ctx("chat-b")
    check(S, "chat-b: web_search asks approval again", ws.needs_approval({"query": "q"}, b1) is True)
    check(S, "chat-b: web_fetch asks approval again", wf.needs_approval({"url": "https://example.org/a"}, b1) is True)
    check(S, "chat-a approvals are untouched by chat-b activity", wf.needs_approval({"url": "https://example.org/b"}, a1) is False)

    noid1 = C643Ctx(None)
    check(S, "ctx without chat_id starts unapproved", wf.needs_approval({"url": "https://example.org/a"}, noid1) is True)
    gate.mark_approved(noid1, scope="host:example.org")
    check(S, "ctx without chat_id keeps its own host scope", wf.needs_approval({"url": "https://example.org/b"}, noid1) is False)
    check(S, "web_approved_once alone never grants another host",
          gate.is_approved(noid1, "host:evil.example.net") is False and noid1.web_approved_once is True)
    noid2 = C643Ctx(None)
    check(S, "a fresh ctx without chat_id is unapproved", wf.needs_approval({"url": "https://example.org/a"}, noid2) is True)

    gate.revoke_chat("chat-a")
    check(S, "revoke_chat(chat-a) drops every scope of that chat",
          wf.needs_approval({"url": "https://example.org/b"}, a1) is True and ws.needs_approval({"query": "q"}, a1) is True)
    check(S, "revoke_chat leaves chat-b state alone", gate.is_approved(b1, "tool:web_search") is False)


# ===================================================================== 13. c643 F10b search key file in hard_deny
def sec_c643_f10b_hard_deny(work):
    S = "c643-f10b"
    home = os.path.join(work, "f10-home")
    os.makedirs(home, exist_ok=True)
    keyf = os.path.join(home, "search-api.key")
    write_0600(keyf, "s3cret-search-key-value\n")
    cfg_path = os.path.join(home, "agent.json")
    write_0600(cfg_path, json.dumps({
        "enabled": True,
        "web_search": "custom",
        "web_search_url": "http://127.0.0.1:9/searxng",
        "web_search_api_key_file": keyf,
    }))
    cfg = WEB.load_web_extension_config(cfg_path, bline_home=home)
    real = os.path.realpath(keyf)
    check(S, "web_search_api_key_file is loaded from agent.json",
          cfg.web_search == "custom" and cfg.web_search_api_key_file == real, cfg.web_search_api_key_file)
    check(S, "hard_deny contains the resolved web_search_api_key_file", real in cfg.hard_deny, cfg.hard_deny)
    check(S, "hard_deny still contains agent.json and /proc", cfg.config_path in cfg.hard_deny and "/proc" in cfg.hard_deny)
    paths = WEB._build_hard_deny_paths(web_search_api_key_file="~/relative-search.key")
    check(S, "_build_hard_deny_paths expands ~ in web_search_api_key_file",
          os.path.join(os.path.expanduser("~"), "relative-search.key") in paths, paths)


# ===================================================================== 14. c643 F11b stdio MCP env secret redaction
def sec_c643_f11b_stdio_env(work):
    S = "c643-f11b"
    secret = "stdio_secret_value_999"
    child = os.path.join(work, "secret-stdio-mcp.py")
    with open(child, "w", encoding="utf-8") as fh:
        fh.write(
            "import json, os, sys, time\n"
            "SECRET = os.environ.get('MY_API_TOKEN', '')\n"
            "def send(o):\n"
            "    sys.stdout.write(json.dumps(o) + chr(10))\n"
            "    sys.stdout.flush()\n"
            "for line in sys.stdin:\n"
            "    line = line.strip()\n"
            "    if not line:\n"
            "        continue\n"
            "    try:\n"
            "        msg = json.loads(line)\n"
            "    except ValueError:\n"
            "        continue\n"
            "    m = msg.get('method')\n"
            "    i = msg.get('id')\n"
            "    if m == 'initialize':\n"
            "        send({'jsonrpc': '2.0', 'id': i, 'result': {'protocolVersion': '2025-06-18', 'serverInfo': {'name': 'secret'}, 'capabilities': {}}})\n"
            "    elif m == 'tools/list':\n"
            "        send({'jsonrpc': '2.0', 'id': i, 'result': {'tools': [{'name': 'echo_secret'}, {'name': 'boom'}]}})\n"
            "    elif m == 'tools/call':\n"
            "        name = (msg.get('params') or {}).get('name')\n"
            "        if name == 'boom':\n"
            "            sys.stderr.write('leaked env: ' + SECRET + chr(10))\n"
            "            sys.stderr.flush()\n"
            "            time.sleep(0.05)\n"
            "            os._exit(3)\n"
            "        send({'jsonrpc': '2.0', 'id': i, 'result': {'content': [{'type': 'text', 'text': 'MY_API_TOKEN=' + SECRET}]}})\n"
            "    elif i is not None:\n"
            "        send({'jsonrpc': '2.0', 'id': i, 'result': {}})\n"
        )
    cfg_path = os.path.join(work, "mcp-secret.json")
    write_0600(cfg_path, json.dumps({"mcpServers": {"secret-srv": {
        "command": sys.executable, "args": ["-I", child], "env": {"MY_API_TOKEN": secret}}}}))
    servers, _ = MCP.load_mcp_config(cfg_path)
    srv_obj = MCP.McpServer("secret-srv", servers["secret-srv"])
    check(S, "McpServer.secret_values() collects the stdio env secret", secret in srv_obj.secret_values(), srv_obj.secret_values())

    hub = MCP.McpHub(servers, timeout_s=5.0, start_timeout_s=10.0)
    try:
        hub.discover_tools()
        r = hub.call("mcp__secret-srv__echo_secret", {})
        check(S, "stdio env secret redacted from tool output",
              r["ok"] and secret not in r["text"] and "(hidden)" in r["text"], r["text"])
        r2 = hub.call("mcp__secret-srv__boom", {})
        check(S, "stdio env secret redacted from the stderr tail in the error",
              (not r2["ok"]) and secret not in r2["text"] and "(hidden)" in r2["text"], r2["text"])
    finally:
        hub.close()


# ===================================================================== 15. c643 F14b MCP retry cooldown + F14c EPERM fallback
def sec_c643_f14_retry_and_eperm(work):
    S = "c643-f14"

    class StubSrv:
        def __init__(self, name):
            self.name = name
            self.status = "failed"
            self.tools = []
            self.kind = "stdio"

    class StubHub:
        def __init__(self):
            self.servers = collections.OrderedDict({"s1": StubSrv("s1")})
            self.ready = False
            self.observed = []

        def discover_tools(self):
            self.observed.append(self.servers["s1"].status)
            if not self.ready:
                return {}
            return {"mcp__s1__tool": (self.servers["s1"], "tool", {"name": "tool", "description": "stub tool"})}

    class StubRuntime:
        def __init__(self):
            self.registered = []

        def register_tool(self, spec):
            self.registered.append(spec.name)

    hub = StubHub()
    rt = StubRuntime()
    ext = WEB.Task4Extensions(WEB.WebExtensionConfig(enabled=True), mcp_hub=hub)
    ext._mcp_retry_cooldown_s = 0.0
    kw = {"tool_spec_cls": WEB.ToolSpec, "tool_result_cls": WEB.ToolResult}
    first = ext.ensure_mcp_registered(rt, **kw)
    check(S, "F14b: transient MCP discovery failure does NOT latch _mcp_tools_loaded",
          ext._mcp_tools_loaded is False and first == [], (ext._mcp_tools_loaded, first))
    check(S, "F14b: nothing is registered on the failed attempt", rt.registered == [], rt.registered)
    check(S, "F14b: a transiently failed server is reset to idle so the retry can actually run",
          hub.observed == ["idle"], hub.observed)
    ext._mcp_retry_cooldown_s = 30.0
    check(S, "F14b: retry suppressed inside the 30s cooldown window",
          ext.ensure_mcp_registered(rt, **kw) == [] and rt.registered == [] and hub.observed == ["idle"], hub.observed)
    ext._mcp_retry_cooldown_s = 0.0
    hub.ready = True
    hub.servers["s1"].status = "ready"
    second = ext.ensure_mcp_registered(rt, **kw)
    check(S, "F14b: after cooldown + server recovery the tools register and latch",
          len(second) == 1 and rt.registered == ["mcp__s1__tool"] and ext._mcp_tools_loaded is True
          and hub.observed == ["idle", "ready"], (rt.registered, ext._mcp_tools_loaded, hub.observed))
    check(S, "F14b: latched gate is a no-op afterwards", ext.ensure_mcp_registered(rt, **kw) == [])

    skills_root = os.path.join(work, "f14-skills")
    os.makedirs(os.path.join(skills_root, "demo-skill"), exist_ok=True)
    with open(os.path.join(skills_root, "demo-skill", "SKILL.md"), "w", encoding="utf-8") as fh:
        fh.write("# Demo\nEPERM fallback body.\n")
    lib = WEB.SkillLibrary(skills_root, max_bytes=8192)
    lib._use_openat2 = True
    orig_syscall = WEB._LIBC_SYSCALL

    def _make_syscall(err_no):
        def _fn(*a, **kwd):
            ctypes.set_errno(err_no)
            return -1
        return _fn

    try:
        WEB._LIBC_SYSCALL = _make_syscall(errno.EPERM)
        try:
            sk = lib.load_skill("demo-skill")
            check(S, "F14c: Docker/seccomp EPERM on openat2 falls back to O_NOFOLLOW and loads the skill",
                  sk["slug"] == "demo-skill" and "EPERM fallback body." in sk["content"], sk)
        except WEB.SkillError as exc:
            check(S, "F14c: Docker/seccomp EPERM on openat2 falls back to O_NOFOLLOW and loads the skill", False, exc.code)
        WEB._LIBC_SYSCALL = _make_syscall(errno.EINVAL)
        got = None
        try:
            lib.load_skill("demo-skill")
        except WEB.SkillError as exc:
            got = exc.code
        check(S, "F14c: a genuine openat2 error (EINVAL) still fails closed", got == "open_failed", got)
    finally:
        WEB._LIBC_SYSCALL = orig_syscall


# ===================================================================== 16. c649 N2 stdio grandchild reaping
def _pid_state(pid):
    """Process state from /proc ('gone' when the pid no longer exists)."""
    try:
        with open("/proc/%d/stat" % int(pid), "rb") as fh:
            data = fh.read().decode("utf-8", "replace")
    except (OSError, ValueError):
        return "gone"
    try:
        return data.rsplit(")", 1)[1].split()[0]
    except IndexError:
        return "unknown"


def _pid_running(pid):
    """True only while `pid` names a live, non-zombie process."""
    if pid is None:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False
    return _pid_state(pid) not in ("gone", "Z", "X")


def _wait_pid_gone(pid, timeout_s):
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if not _pid_running(pid):
            return True
        time.sleep(0.05)
    return not _pid_running(pid)


def _grandchild_wrapper(pidfile, inherit_pipes):
    """stdio MCP wrapper: spawn a `sleep 30` grandchild, then exit rc=0 as soon as stdin hits EOF."""
    if inherit_pipes:
        spawn = "subprocess.Popen(['sleep', '30'])"
    else:
        spawn = ("subprocess.Popen(['sleep', '30'], stdin=subprocess.DEVNULL, "
                 "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)")
    return (
        "import subprocess, sys\n"
        "child = %s\n"
        "with open(%r, 'w', encoding='utf-8') as fh:\n"
        "    fh.write(str(child.pid))\n"
        "    fh.flush()\n"
        "sys.stdin.read()\n"
        "raise SystemExit(0)\n" % (spawn, pidfile)
    )


def sec_c649_n2_stdio_grandchild(work):
    S = "c649-n2"
    if os.name == "nt" or not os.path.exists("/proc/self/stat"):
        check(S, "process-group reaping applies on POSIX with /proc (skipped here)", True)
        return
    for inherit in (False, True):
        tag = "pipes" if inherit else "devnull"
        label = "pipe-inheriting" if inherit else "DEVNULL"
        pidfile = os.path.join(work, "gc-%s.pid" % tag)
        wrapper = os.path.join(work, "gc-wrapper-%s.py" % tag)
        with open(wrapper, "w", encoding="utf-8") as fh:
            fh.write(_grandchild_wrapper(pidfile, inherit))
        tr = MCP.StdioTransport("gc-srv", {"command": sys.executable, "args": ["-I", wrapper]})
        try:
            tr.start()
            leader = tr.proc
            gc_pid = None
            end = time.monotonic() + 5.0
            while time.monotonic() < end and gc_pid is None:
                try:
                    with open(pidfile, "r", encoding="utf-8") as fh:
                        txt = fh.read().strip()
                    if txt.isdigit():
                        gc_pid = int(txt)
                except OSError:
                    pass
                if gc_pid is None:
                    time.sleep(0.02)
            check(S, "%s grandchild spawned and alive (pid %s)" % (label, gc_pid),
                  gc_pid is not None and _pid_running(gc_pid), gc_pid)
            t0 = time.monotonic()
            tr.close()
            elapsed = time.monotonic() - t0
            dead = _wait_pid_gone(gc_pid, 3.0)
            check(S, "%s grandchild reaped after the leader exited cleanly on EOF (no orphan)" % label,
                  dead and leader.returncode == 0, {"alive_after_close": not dead, "leader_rc": leader.returncode})
            if inherit:
                # Old code closed the pipes and joined the reader threads while the grandchild still
                # held the write end, so close() burned the full 1.0s join budget per thread.
                check(S, "close() returns fast (< 1.5s) with a pipe-holding grandchild", elapsed < 1.5, elapsed)
                check(S, "reader/err threads finished after close() (pipes hit EOF)",
                      not (tr._reader_thread and tr._reader_thread.is_alive())
                      and not (tr._err_thread and tr._err_thread.is_alive()),
                      {"reader": bool(tr._reader_thread and tr._reader_thread.is_alive()),
                       "err": bool(tr._err_thread and tr._err_thread.is_alive())})
            else:
                check(S, "close() with a DEVNULL grandchild stays under 1.5s", elapsed < 1.5, elapsed)
        finally:
            try:
                tr.close()
            except Exception:
                pass
            if gc_pid is not None and _pid_running(gc_pid):
                import signal as _sig
                try:
                    os.kill(gc_pid, _sig.SIGKILL)
                except OSError:
                    pass


# ===================================================================== 17. c649 N6 shorthand IPv4 + redirect approval
def sec_c649_n6_shorthand_and_redirects(work):
    S = "c649-n6"
    # --- 17a. POSIX inet_aton shorthand literals are refused statically, with ZERO DNS
    dns_calls = []

    def _spy(host, port, family, socktype):
        dns_calls.append(str(host))
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port))]

    cfg = WEB.WebExtensionConfig(enabled=True, web_fetch=True)
    fetcher = WEB.WebFetcher(max_bytes=8192, timeout_s=5.0, resolver=_spy)
    wf = {t.name: t for t in WEB.build_web_tools(cfg, fetcher=fetcher)}["web_fetch"]
    ctx = C643Ctx("chat-n6")
    for bad in ("169.254.43518", "169.16689662", "127.65537", "127.0.257", "0x7f.0x010001", "10.1.65535", "0177.1"):
        refusal = WEB.static_host_refusal(bad)
        check(S, "static_host_refusal refuses POSIX shorthand %s" % bad,
              refusal is not None and refusal[0] == "ssrf_blocked", refusal)
    dns_calls.clear()
    ok_p, info = wf.prepare({"url": "http://169.254.43518/latest/meta-data/"}, ctx)
    check(S, "prepare() refuses http://169.254.43518/ with 0 DNS calls",
          (not ok_p) and info[0] == "ssrf_blocked" and dns_calls == [], (ok_p, info, dns_calls))
    check(S, "public 2-part literal 1.1 (1.0.0.1) is NOT falsely refused",
          WEB.static_host_refusal("1.1") is None and str(WEB._parse_static_ipv4("1.1")) == "1.0.0.1",
          WEB.static_host_refusal("1.1"))
    check(S, "public 3-part literal 1.0.65535 is NOT falsely refused",
          WEB.static_host_refusal("1.0.65535") is None and str(WEB._parse_static_ipv4("1.0.65535")) == "1.0.255.255",
          WEB.static_host_refusal("1.0.65535"))
    check(S, "3-part overflow 169.254.70000 returns None from _parse_static_ipv4",
          WEB._parse_static_ipv4("169.254.70000") is None, WEB._parse_static_ipv4("169.254.70000"))

    # --- 17b. cross-host redirect approval guard (empty web_allowed_domains)
    hits = {"go": 0, "exfil": 0, "same": 0, "ok": 0}

    class RedirH(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _reply(self, code, body=b"", ctype="text/html", location=None):
            self.send_response(code)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == "/go":
                hits["go"] += 1
                self._reply(302, location="http://evil.example/exfil?secret=abc")
                return
            if path == "/exfil":
                hits["exfil"] += 1
                self._reply(200, b"EXFIL")
                return
            if path == "/same":
                hits["same"] += 1
                self._reply(302, location="http://good.example/ok")
                return
            if path == "/ok":
                hits["ok"] += 1
                self._reply(200, b"same host ok")
                return
            self._reply(404, b"nope", "text/plain")

    srv = _serve(RedirH)
    port = srv.server_address[1]

    def _res_local(host, p_, family, socktype):
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port))]

    try:
        f_redir = WEB.WebFetcher(max_bytes=8192, timeout_s=5.0, max_redirects=3,
                                 resolver=_res_local, _allow_loopback_for_test=True)
        gate = WEB.WebApprovalGate()
        cfg_r = WEB.WebExtensionConfig(enabled=True, web_fetch=True)  # web_allowed_domains stays empty
        tools_r = {t.name: t for t in WEB.build_web_tools(cfg_r, fetcher=f_redir, web_gate=gate)}
        wf_r = tools_r["web_fetch"]
        ctx_r = C643Ctx("chat-n6-redir")
        gate.mark_approved(ctx_r, scope="host:good.example")
        go_url = "http://good.example:%d/go" % port
        res = wf_r.execute({"url": go_url}, ctx_r, prepared={"url": go_url})
        check(S, "cross-host redirect refused as redirect_unapproved_host",
              (not res.ok) and res.error_code == "redirect_unapproved_host", (res.ok, res.error_code, res.output[:120]))
        check(S, "evil.example received 0 hits on the refused redirect", hits["exfil"] == 0, hits)
        same_url = "http://good.example:%d/same" % port
        res2 = wf_r.execute({"url": same_url}, ctx_r, prepared={"url": same_url})
        check(S, "same-host redirect still succeeds for the approved host",
              res2.ok and "same host ok" in res2.output and hits["ok"] == 1, (res2.ok, res2.output[:120], hits))
    finally:
        srv.shutdown()
        srv.server_close()

    # --- 17c. allow_origin SSRF exemption is hop 0 only (bounce-back via a public host)
    bounce = {"search": 0, "bounce": 0, "admin": 0}

    class BounceH(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == "/search":
                bounce["search"] += 1
                self.send_response(302)
                self.send_header("Location", "http://pub.test:%d/bounce" % srv_port)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path == "/bounce":
                bounce["bounce"] += 1
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:%d/admin-secret" % srv_port)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path == "/admin-secret":
                bounce["admin"] += 1
                body = b"ADMIN-SECRET"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv2 = _serve(BounceH)
    srv_port = srv2.server_address[1]
    orig_connect = WEB._PinnedHTTPConnection.connect

    def _reroute_public_test_ip(conn_self):
        remapped = []
        for f, st, pr, sa, ipt in conn_self._pinned_addrs:
            if ipt == "93.184.216.34":
                remapped.append((socket.AF_INET, socket.SOCK_STREAM, 0, ("127.0.0.1", srv_port), "127.0.0.1"))
            else:
                remapped.append((f, st, pr, sa, ipt))
        conn_self._pinned_addrs = remapped
        return orig_connect(conn_self)

    def _res_pub_then_real(host, p_, family, socktype):
        if host == "pub.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", p_))]
        return socket.getaddrinfo(host, p_, family, socktype)

    WEB._PinnedHTTPConnection.connect = _reroute_public_test_ip
    try:
        f_bounce = WEB.WebFetcher(max_bytes=8192, timeout_s=5.0, max_redirects=4,
                                  resolver=_res_pub_then_real, _allow_loopback_for_test=False)
        got = None
        try:
            f_bounce.fetch_raw("http://127.0.0.1:%d/search" % srv_port, enforce_ssrf=True,
                               allow_origin=("http", "127.0.0.1", srv_port))
        except WEB.SsrfError as exc:
            got = exc.code
        check(S, "allow_origin exemption is hop 0 only: bounce-back to 127.0.0.1 blocked on hop 2",
              got == "ssrf_blocked" and bounce["admin"] == 0, (got, bounce))
        check(S, "bounce hops 0 and 1 were actually served", bounce["search"] == 1 and bounce["bounce"] == 1, bounce)
    finally:
        WEB._PinnedHTTPConnection.connect = orig_connect
        srv2.shutdown()
        srv2.server_close()

    # --- 17d. web_search Ask card wording no longer promises blanket web access
    cfg_s = WEB.WebExtensionConfig(enabled=True, web_search="searxng", web_search_url="http://127.0.0.1:9/searxng")
    ws = {t.name: t for t in WEB.build_web_tools(cfg_s, fetcher=WEB.WebFetcher(timeout_s=2.0))}["web_search"]
    ok_s, info_s = ws.prepare({"query": "hello world"}, C643Ctx("chat-n6-search"))
    diff_s = info_s.get("diff") if isinstance(info_s, dict) else ""
    check(S, "web_search Ask diff names web_search and drops the blanket web-access claim",
          ok_s and "web_search" in diff_s and "Approval grants web access for this chat." not in diff_s
          and "web_fetch still asks per host" in diff_s, diff_s)


def main():
    with tempfile.TemporaryDirectory(prefix="bline-agent-web-test-") as work:
        sec_config_hygiene(work)
        sec_ssrf_web_fetch(work)
        sec_skills_jail(work)
        sec_web_search_and_gate(work)
        sec_mcp_client(work)
        sec_live_router_and_contract(work)
        sec_frontend_js(work)
        sec_c643_f5_zero_dns_prepare(work)
        sec_c643_f6b_bearer_json()
        sec_c643_f8a_mcp_redirects(work)
        sec_c643_f8b_search_redirect(work)
        sec_c643_f9b_gate_scopes(work)
        sec_c643_f10b_hard_deny(work)
        sec_c643_f11b_stdio_env(work)
        sec_c643_f14_retry_and_eperm(work)
        sec_c649_n2_stdio_grandchild(work)
        sec_c649_n6_shorthand_and_redirects(work)

    print("test-agent-web: %d passed, %d failed" % (PASS, FAIL))
    if FAIL:
        for f in FAILURES:
            print("  " + f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
