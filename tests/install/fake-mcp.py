#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#
# Deterministic stdlib-only fake MCP server for offline host tests (stdio and Streamable HTTP).
# Supports:
#   * `python3 -I tests/install/fake-mcp.py --transport stdio [--page-size N] [--server-name NAME]`
#   * `python3 -I tests/install/fake-mcp.py --transport http --port 0 [--sse] [--require-auth VALUE]
#        [--expire-after N] [--oversize-bytes N]`
#
# Tools exposed:
#   * echo(text)             -> echoes text back
#   * dump_env()             -> JSON dump of process os.environ (verifies env secret scrubbing)
#   * big_output(size)       -> returns `size` bytes of 'X' (verifies output truncation)
#   * slow_tool(delay_s)     -> sleeps `delay_s` seconds (verifies per-call timeout & cancel)
#   * fail_tool(mode)        -> returns `isError: true` or JSON-RPC error
#   * leak_key(secret)       -> returns text containing `secret` (verifies secret redaction)
#   * rich_blocks()          -> returns text + resource + resource_link + image blocks

import argparse
import base64
import json
import os
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.dont_write_bytecode = True

PROTOCOL = "2025-06-18"

TOOLS = [
    {
        "name": "echo",
        "description": "Echo input text back.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "dump_env",
        "description": "Return sorted environment variables seen by this MCP server.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "big_output",
        "description": "Return a large text block to verify truncation.",
        "inputSchema": {
            "type": "object",
            "properties": {"size": {"type": "integer"}},
        },
    },
    {
        "name": "slow_tool",
        "description": "Sleep for delay_s seconds to test per-call timeout and cancellation.",
        "inputSchema": {
            "type": "object",
            "properties": {"delay_s": {"type": "number"}},
        },
    },
    {
        "name": "fail_tool",
        "description": "Return a tool error or JSON-RPC error.",
        "inputSchema": {
            "type": "object",
            "properties": {"mode": {"type": "string"}},
        },
    },
    {
        "name": "leak_key",
        "description": "Echo a secret value to verify client-side redaction.",
        "inputSchema": {
            "type": "object",
            "properties": {"secret": {"type": "string"}},
        },
    },
    {
        "name": "rich_blocks",
        "description": "Return mixed MCP content block types.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def handle_rpc(msg, state):
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if method == "notifications/initialized":
        state["initialized"] = True
        return None
    if method == "notifications/cancelled":
        state["cancelled"].append(params.get("requestId"))
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}

    if method == "initialize":
        proto = str(params.get("protocolVersion") or PROTOCOL)
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": state["server_name"], "version": "1.0.0"},
            },
        }

    if method == "tools/list":
        page_size = state["page_size"]
        cursor = params.get("cursor")
        start = int(cursor) if (isinstance(cursor, str) and cursor.isdigit()) else 0
        chunk = TOOLS[start : start + page_size] if page_size > 0 else TOOLS
        nxt = str(start + page_size) if (page_size > 0 and start + page_size < len(TOOLS)) else None
        res = {"tools": chunk}
        if nxt is not None:
            res["nextCursor"] = nxt
        return {"jsonrpc": "2.0", "id": rid, "result": res}

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if name == "echo":
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": "echo: " + str(args.get("text", ""))}]},
            }
        if name == "dump_env":
            payload = json.dumps(dict(sorted(os.environ.items())))
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": payload}]},
            }
        if name == "big_output":
            sz = max(1, min(500000, int(args.get("size", 80000))))
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": "X" * sz}]},
            }
        if name == "slow_tool":
            delay = max(0.0, min(30.0, float(args.get("delay_s", 2.0))))
            time.sleep(delay)
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": "slept %.2fs" % delay}]},
            }
        if name == "fail_tool":
            if args.get("mode") == "rpc":
                return {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "error": {"code": -32000, "message": "simulated rpc failure"},
                }
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"isError": True, "content": [{"type": "text", "text": "simulated tool failure"}]},
            }
        if name == "leak_key":
            sec = str(args.get("secret", ""))
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": "leaked=%s Authorization: Bearer %s" % (sec, sec)}]},
            }
        if name == "rich_blocks":
            png_stub = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "content": [
                        {"type": "text", "text": "line-one"},
                        {"type": "resource", "resource": {"uri": "mem://doc", "text": "res-text"}},
                        {"type": "resource_link", "name": "Manual", "uri": "https://example.org/manual"},
                        {"type": "image", "mimeType": "image/png", "data": png_stub},
                    ]
                },
            }
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "error": {"code": -32602, "message": "unknown tool: %s" % name},
        }

    if rid is not None:
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "error": {"code": -32601, "message": "method not found: %s" % method},
        }
    return None


def run_stdio(args):
    state = {"server_name": args.server_name, "page_size": args.page_size, "initialized": False, "cancelled": []}
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        resp = handle_rpc(msg, state)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def run_http(args):
    lock = threading.Lock()
    state = {
        "server_name": args.server_name,
        "page_size": args.page_size,
        "initialized": False,
        "cancelled": [],
        "sessions": set(),
        "deleted": [],
        "call_count": 0,
    }

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, status, raw, ctype="application/json", extra=None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_DELETE(self):
            sid = self.headers.get("Mcp-Session-Id")
            with lock:
                if sid:
                    state["sessions"].discard(sid)
                    state["deleted"].append(sid)
            self._send(200, b'{"ok":true}')

        def do_GET(self):
            if self.path == "/stats":
                with lock:
                    payload = json.dumps({
                        "sessions": sorted(state["sessions"]),
                        "deleted": list(state["deleted"]),
                        "call_count": state["call_count"],
                    }).encode("utf-8")
                self._send(200, payload)
                return
            self._send(404, b'{"error":"not found"}')

        def do_POST(self):
            if args.require_auth:
                if self.headers.get("Authorization") != args.require_auth:
                    self._send(401, b'{"error":"unauthorized"}')
                    return
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n > 0 else b""
            try:
                msg = json.loads(body.decode("utf-8"))
            except ValueError:
                self._send(400, b'{"error":"bad json"}')
                return

            method = msg.get("method")
            sid = self.headers.get("Mcp-Session-Id")
            extra_hdrs = {}
            if method == "initialize":
                new_sid = "sess-" + secrets.token_hex(6)
                with lock:
                    state["sessions"].add(new_sid)
                extra_hdrs["Mcp-Session-Id"] = new_sid
            else:
                with lock:
                    if sid and sid not in state["sessions"]:
                        self._send(404, b'{"error":"session expired"}')
                        return
                    if method == "tools/call":
                        state["call_count"] += 1
                        if args.expire_after > 0 and state["call_count"] == args.expire_after:
                            if sid:
                                state["sessions"].discard(sid)
                            self._send(404, b'{"error":"simulated session expiry"}')
                            return

            if args.oversize_bytes > 0 and method == "tools/call":
                huge = (b'{"jsonrpc":"2.0","id":' + str(msg.get("id")).encode() + b',"result":{"content":[{"type":"text","text":"'
                        + (b"A" * args.oversize_bytes) + b'"}]}}')
                self._send(200, huge, extra=extra_hdrs)
                return

            resp = handle_rpc(msg, state)
            if resp is None:
                self._send(202, b"", extra=extra_hdrs)
                return
            if args.sse:
                note = json.dumps({"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}})
                ans = json.dumps(resp, ensure_ascii=False)
                sse_body = ("data: %s\n\ndata: %s\n\n" % (note, ans)).encode("utf-8")
                self._send(200, sse_body, ctype="text/event-stream", extra=extra_hdrs)
            else:
                self._send(200, json.dumps(resp, ensure_ascii=False).encode("utf-8"), extra=extra_hdrs)

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), H)
    srv.daemon_threads = True
    port = srv.server_address[1]
    sys.stdout.write(json.dumps({"port": port, "url": "http://127.0.0.1:%d/mcp" % port}) + "\n")
    sys.stdout.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


def main():
    ap = argparse.ArgumentParser(description="Fake MCP server for B-Line offline host tests.")
    ap.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--sse", action="store_true", help="Respond with text/event-stream in HTTP mode")
    ap.add_argument("--require-auth", default="", help="Require exact Authorization header in HTTP mode")
    ap.add_argument("--expire-after", type=int, default=0, help="Expire session with 404 on Nth tools/call")
    ap.add_argument("--oversize-bytes", type=int, default=0, help="Return an oversized JSON response on tools/call")
    ap.add_argument("--page-size", type=int, default=3, help="Pagination size for tools/list (tests pagination)")
    ap.add_argument("--server-name", default="fake-mcp")
    args = ap.parse_args()
    if args.transport == "stdio":
        run_stdio(args)
    else:
        run_http(args)


if __name__ == "__main__":
    main()
