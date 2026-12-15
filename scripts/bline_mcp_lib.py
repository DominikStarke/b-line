#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#
# Opt-in stdlib-only MCP (Model Context Protocol) JSON-RPC 2.0 client for B-Line's built-in agent.
# Works under `python3 -I` (isolated mode, zero third-party packages, sys.dont_write_bytecode=True).
#
# Adapted ideas credited to Niko1221's Strata (MIT, terminal/serve/mcp.py & SAFETY.md), hardened for B-Line:
#   * OFF by default unless $BLINE_HOME/agent.json enables agent tools and configures `mcp_config`.
#   * Reads Claude Desktop's `{"mcpServers": {...}}` shape (or `mcp_servers`) from a mode-0600 regular file.
#   * Supports stdio (newline-delimited JSON-RPC 2.0) and Streamable HTTP (JSON + SSE responses).
#   * Lazy start on first discovery/call + idle auto-stop (default 5 min) with ZERO background threads
#     and ZERO child processes when unused or idle.
#   * Subprocess env scrubbing (strips BLINE_TAG and *KEY*, *TOKEN*, *SECRET*, *PASSWORD*, *CREDENTIAL*,
#     *AUTH* from inherited env before overlaying explicit server env); never shell=True.
#   * Exposes tools as `mcp__<server>__<tool>` with Ask approval required on every call, per-call timeouts,
#     output truncation, and active-key/header redaction.

import collections
import http.client
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import threading
import time
import urllib.parse

sys.dont_write_bytecode = True

PROTOCOL = "2025-06-18"
DEFAULT_TIMEOUT_S = 60.0
DEFAULT_START_TIMEOUT_S = 60.0
DEFAULT_IDLE_TIMEOUT_S = 300.0
DEFAULT_MAX_RESULT_CHARS = 32 * 1024
MAX_CONFIG_BYTES = 256 * 1024
MAX_HTTP_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_STDIO_LINE_BYTES = 4 * 1024 * 1024
MAX_TOOLS_PAGES = 100
MAX_TOOLS_PER_SERVER = 500
MAX_HTTP_REDIRECTS = 5
FAILED_RETRY_COOLDOWN_S = 10.0

_SCRUB_ENV_SUBSTRINGS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "AUTH")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Token stop-set keeps quotes/braces/brackets out of the match so redacting inside JSON stays valid JSON.
_BEARER_RE = re.compile(r"(Authorization\s*:\s*Bearer\s+)[^\s\"'`}\]]+", re.IGNORECASE)
_CLEAN_RE = re.compile(r"[^A-Za-z0-9_-]")

# Statically-known loopback names (never resolved through DNS).
_LOOPBACK_HOST_NAMES = ("localhost", "ip6-localhost", "ip6-loopback")
_AGENT_WEB_MOD = None
_AGENT_WEB_TRIED = False


class McpError(RuntimeError):
    """An MCP server answered with an error, stopped, or could not be reached."""


class McpTimeout(McpError):
    """An MCP request exceeded its per-call timeout."""


class McpCancelled(McpError):
    """An MCP request was cancelled (e.g. user pressed Stop)."""


class McpConfigError(ValueError):
    """An mcp.json file failed safety or schema validation."""


def scrub_subprocess_env(env=None):
    """Return a scrubbed environment dict for child processes (adapted from Strata SAFETY.md).

    Removes BLINE_TAG and any variable whose upper-cased name contains KEY, TOKEN, SECRET,
    PASSWORD, CREDENTIAL, or AUTH.
    """
    src = os.environ if env is None else env
    out = {}
    for k, v in src.items():
        ku = str(k).upper()
        if ku == "BLINE_TAG":
            continue
        if any(tok in ku for tok in _SCRUB_ENV_SUBSTRINGS):
            continue
        out[str(k)] = str(v)
    return out


def redact_secrets(text, api_key=None, extra_secrets=()):
    """Strip the active API key, extra secret values, Bearer tokens, and control chars."""
    if text is None:
        return ""
    out = str(text)
    if api_key:
        out = out.replace(str(api_key), "(hidden)")
    for sec in extra_secrets or ():
        if sec and isinstance(sec, str) and len(sec) >= 4:
            out = out.replace(sec, "(hidden)")
    out = _BEARER_RE.sub(r"\1(hidden)", out)
    return _CTRL_RE.sub("", out)


def _is_subpath(path, parent):
    try:
        return os.path.commonpath([path, parent]) == parent
    except ValueError:
        return False


def _static_loopback_host(host):
    """True when `host` is a statically-known loopback name or 127.0.0.0/8 / ::1 literal (ZERO DNS)."""
    h = str(host or "").strip().strip(".").lower()
    if h in _LOOPBACK_HOST_NAMES:
        return True
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if not h or "%" in h:
        return False
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return bool(ip.is_loopback)


def _agent_web_gate():
    """Lazily load the sibling bline_agent_web.py SSRF gate (import-time load would recurse)."""
    global _AGENT_WEB_MOD, _AGENT_WEB_TRIED
    if _AGENT_WEB_MOD is not None:
        return _AGENT_WEB_MOD
    if _AGENT_WEB_TRIED:
        return None
    _AGENT_WEB_TRIED = True
    try:
        existing = sys.modules.get("bline_agent_web")
        if existing is not None and hasattr(existing, "resolve_allowed"):
            _AGENT_WEB_MOD = existing
            return _AGENT_WEB_MOD
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bline_agent_web.py")
        if not os.path.isfile(path):
            return None
        spec = importlib.util.spec_from_file_location("bline_mcp_lib_agent_web", path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _AGENT_WEB_MOD = mod if hasattr(mod, "resolve_allowed") else None
        return _AGENT_WEB_MOD
    except Exception:
        _AGENT_WEB_MOD = None
        return None


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection pinned to an already-vetted sockaddr (defeats DNS rebinding on redirect hops)."""

    def __init__(self, display_host, port, pinned_addrs, timeout):
        super().__init__(display_host, port, timeout=timeout)
        self._pinned_addrs = pinned_addrs

    def connect(self):
        last_err = None
        for family, socktype, proto, sockaddr, _ in self._pinned_addrs:
            sock = None
            try:
                sock = socket.socket(family, socktype, proto)
                sock.settimeout(self.timeout)
                sock.connect(sockaddr)
                self.sock = sock
                return
            except OSError as exc:
                last_err = exc
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
        raise last_err or OSError("could not connect to pinned address")


class _PinnedHTTPSConnection(_PinnedHTTPConnection):
    """HTTPSConnection pinned to an already-vetted sockaddr with TLS SNI/cert check on the real host."""

    def __init__(self, display_host, port, pinned_addrs, timeout, ssl_context=None):
        super().__init__(display_host, port, pinned_addrs, timeout)
        self._display_host = display_host
        self._ssl_context = ssl_context or ssl.create_default_context()

    def connect(self):
        super().connect()
        try:
            self.sock = self._ssl_context.wrap_socket(self.sock, server_hostname=self._display_host)
        except Exception:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
            raise


def _clean_ident(name):
    cleaned = _CLEAN_RE.sub("_", str(name or "")).strip("_")
    return cleaned or "x"


def _validate_http_url(url, where):
    if not isinstance(url, str) or not url.strip():
        raise McpConfigError("%s: 'url' must be a non-empty string" % where)
    u_str = url.strip()
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in u_str):
        raise McpConfigError("%s: 'url' contains whitespace or control characters" % where)
    p = urllib.parse.urlsplit(u_str)
    scheme = (p.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise McpConfigError("%s: 'url' scheme must be http or https" % where)
    if not p.hostname:
        raise McpConfigError("%s: 'url' is missing a hostname" % where)
    if p.username is not None or p.password is not None:
        raise McpConfigError("%s: credentials in 'url' are not allowed; use 'headers'" % where)
    try:
        port = p.port
    except ValueError:
        raise McpConfigError("%s: 'url' has an invalid port" % where)
    if port is not None and (port < 1 or port > 65535):
        raise McpConfigError("%s: 'url' port out of range" % where)
    return u_str


def _validate_server_entry(name, cfg, where, hard_deny=()):
    if not isinstance(name, str) or not name.strip():
        raise McpConfigError("%s: server name must be a non-empty string" % where)
    if not isinstance(cfg, dict):
        raise McpConfigError("%s: server %r must be an object with 'command' or 'url'" % (where, name))
    if cfg.get("disabled") is True:
        return None
    if cfg.get("url") is not None:
        if str(cfg.get("type") or "").lower() == "sse":
            raise McpConfigError(
                "%s: server %r uses legacy SSE transport ('type': 'sse'); use Streamable HTTP instead" % (where, name)
            )
        url = _validate_http_url(cfg.get("url"), "%s (%s)" % (where, name))
        raw_headers = cfg.get("headers") or {}
        if not isinstance(raw_headers, dict):
            raise McpConfigError("%s: server %r 'headers' must be an object" % (where, name))
        headers = {}
        for hk, hv in raw_headers.items():
            if not isinstance(hk, str) or not isinstance(hv, str):
                raise McpConfigError("%s: server %r header keys and values must be strings" % (where, name))
            if any(c in hk or c in hv for c in ("\r", "\n", "\x00")):
                raise McpConfigError("%s: server %r header contains invalid control characters" % (where, name))
            headers[hk] = hv
        return {"transport": "http", "url": url, "headers": headers}

    cmd = cfg.get("command")
    if not isinstance(cmd, str) or not cmd.strip() or "\x00" in cmd:
        raise McpConfigError("%s: server %r needs a valid 'command' or 'url'" % (where, name))
    raw_args = cfg.get("args") or []
    if not isinstance(raw_args, list):
        raise McpConfigError("%s: server %r 'args' must be a list" % (where, name))
    args = []
    for a in raw_args:
        if not isinstance(a, (str, int, float)) or isinstance(a, bool):
            raise McpConfigError("%s: server %r 'args' items must be strings" % (where, name))
        sa = str(a)
        if "\x00" in sa:
            raise McpConfigError("%s: server %r 'args' contains null byte" % (where, name))
        args.append(sa)
    raw_env = cfg.get("env") or {}
    if not isinstance(raw_env, dict):
        raise McpConfigError("%s: server %r 'env' must be an object" % (where, name))
    env = {}
    for ek, ev in raw_env.items():
        if not isinstance(ek, str) or not isinstance(ev, str) or "\x00" in ek or "\x00" in ev:
            raise McpConfigError("%s: server %r 'env' keys and values must be strings without null bytes" % (where, name))
        env[ek] = ev
    cwd = cfg.get("cwd")
    clean_cwd = None
    if cwd is not None and cwd != "":
        if not isinstance(cwd, str) or "\x00" in cwd:
            raise McpConfigError("%s: server %r 'cwd' must be a valid directory path" % (where, name))
        exp = os.path.abspath(os.path.expanduser(cwd))
        try:
            lst = os.lstat(exp)
        except OSError:
            raise McpConfigError("%s: server %r 'cwd' does not exist" % (where, name))
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            raise McpConfigError("%s: server %r 'cwd' must be a real non-symlink directory" % (where, name))
        real_cwd = os.path.realpath(exp)
        for denied in hard_deny or ():
            if _is_subpath(real_cwd, denied):
                raise McpConfigError("%s: server %r 'cwd' overlaps a hard-denied path" % (where, name))
        clean_cwd = real_cwd
    return {"transport": "stdio", "command": cmd.strip(), "args": args, "env": env, "cwd": clean_cwd}


def load_mcp_config(config_path, hard_deny=()):
    """Load and validate an mcp.json file (Claude Desktop `mcpServers` shape).

    Fails closed on symlinks, group/world-writable files, oversized files, or invalid JSON.
    Returns (servers_dict, warnings_list).
    """
    if not isinstance(config_path, str) or not config_path.strip():
        raise McpConfigError("mcp_config path must be a non-empty string")
    if "\x00" in config_path:
        raise McpConfigError("mcp_config path contains null byte")
    path = os.path.abspath(os.path.expanduser(config_path.strip()))
    try:
        lst = os.lstat(path)
    except OSError:
        raise McpConfigError("mcp config file not found: %s" % os.path.basename(path))
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise McpConfigError("mcp config must be a regular file (not a symlink or special file)")
    mode = stat.S_IMODE(lst.st_mode)
    if mode & 0o022:
        raise McpConfigError("mcp config is group- or world-writable; run chmod 600")
    warnings = []
    if mode & 0o044:
        warnings.append("mcp config is readable by other users; chmod 600 is recommended")
    if lst.st_size > MAX_CONFIG_BYTES:
        raise McpConfigError("mcp config exceeds %d byte limit" % MAX_CONFIG_BYTES)
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (OSError, ValueError, UnicodeDecodeError):
        raise McpConfigError("mcp config is not valid JSON")
    if not isinstance(data, dict):
        raise McpConfigError("mcp config root must be a JSON object")
    block = data.get("mcpServers")
    if block is None:
        block = data.get("mcp_servers")
    if not isinstance(block, dict):
        raise McpConfigError("mcp config must contain a 'mcpServers' object")
    servers = {}
    for srv_name, srv_cfg in block.items():
        clean = _validate_server_entry(srv_name, srv_cfg, "mcp.json", hard_deny=hard_deny)
        if clean is not None:
            servers[str(srv_name).strip()] = clean
    return servers, warnings


class _Slot:
    __slots__ = ("done", "msg", "error")

    def __init__(self):
        self.done = threading.Event()
        self.msg = None
        self.error = None


def _wait_slot(slot, timeout, cancel, what):
    deadline = time.monotonic() + max(0.05, float(timeout))
    while not slot.done.wait(0.05):
        if cancel is not None and cancel.is_set():
            raise McpCancelled("cancelled")
        if time.monotonic() >= deadline:
            raise McpTimeout("%s timed out after %.1fs" % (what, float(timeout)))
    if slot.error is not None:
        raise slot.error
    msg = slot.msg
    if not isinstance(msg, dict):
        raise McpError("%s returned a malformed response" % what)
    if "error" in msg and msg["error"] is not None:
        err = msg["error"] if isinstance(msg["error"], dict) else {"message": str(msg["error"])}
        code = err.get("code")
        detail = str(err.get("message") or "error")
        if code is not None:
            raise McpError("%s (code %s)" % (detail, code))
        raise McpError(detail)
    res = msg.get("result")
    return res if isinstance(res, dict) else {}


class StdioTransport:
    """Newline-delimited JSON-RPC 2.0 over a child process's stdin/stdout (own process group, scrubbed env)."""

    kind = "stdio"

    def __init__(self, name, cfg):
        self.name = name
        self.cfg = cfg
        self.proc = None
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.pending = {}
        self.next_id = 0
        self.stderr = collections.deque(maxlen=40)
        self.protocol = PROTOCOL
        self.ended = False
        self._reader_thread = None
        self._err_thread = None

    def start(self):
        env = scrub_subprocess_env(os.environ)
        env.update(self.cfg.get("env") or {})
        command = self.cfg["command"]
        exe = shutil.which(command, path=env.get("PATH")) or command
        argv = [exe] + list(self.cfg.get("args") or ())
        kwargs = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "cwd": self.cfg.get("cwd") or None,
            "env": env,
            "close_fds": True,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kwargs["start_new_session"] = True
        try:
            self.proc = subprocess.Popen(argv, **kwargs)
        except OSError as exc:
            raise McpError("could not start MCP server %r (%s)" % (self.name, type(exc).__name__))
        self.ended = False
        self._err_thread = threading.Thread(
            target=self._read_stderr,
            daemon=True,
            name="mcp-err-%s" % _clean_ident(self.name)[:16],
        )
        self._reader_thread = threading.Thread(
            target=self._read_stdout,
            daemon=True,
            name="mcp-io-%s" % _clean_ident(self.name)[:16],
        )
        self._err_thread.start()
        self._reader_thread.start()

    def alive(self):
        return self.proc is not None and self.proc.poll() is None and not self.ended

    @property
    def pid(self):
        return self.proc.pid if self.proc is not None else None

    def _read_stderr(self):
        pipe = self.proc.stderr if self.proc else None
        if pipe is None:
            return
        try:
            while True:
                raw = pipe.readline(8192)
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").rstrip()
                if line:
                    self.stderr.append(line[:400])
        except (OSError, ValueError):
            pass

    def _read_stdout(self):
        pipe = self.proc.stdout if self.proc else None
        if pipe is None:
            return
        try:
            while True:
                raw = pipe.readline(MAX_STDIO_LINE_BYTES + 1)
                if not raw:
                    break
                if len(raw) > MAX_STDIO_LINE_BYTES:
                    self.stderr.append("MCP stdout line exceeded %d bytes" % MAX_STDIO_LINE_BYTES)
                    break
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    self.stderr.append(line[:300])
                    continue
                items = msg if isinstance(msg, list) else [msg]
                for item in items:
                    if isinstance(item, dict):
                        self._dispatch(item)
        except (OSError, ValueError):
            pass
        finally:
            self.ended = True
            if self._err_thread is not None and self._err_thread.is_alive():
                self._err_thread.join(0.5)
            code = self.proc.poll() if self.proc is not None else None
            suffix = " (exit code %s)" % code if code is not None else ""
            err = McpError("MCP server %r stopped%s%s" % (self.name, suffix, self._tail()))
            with self.lock:
                slots = list(self.pending.values())
                self.pending.clear()
            for s in slots:
                s.error = err
                s.done.set()

    def _tail(self):
        return (": " + self.stderr[-1][:240]) if self.stderr else ""

    def _dispatch(self, msg):
        if "method" in msg:
            if "id" in msg:
                try:
                    if msg["method"] == "ping":
                        self._send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
                    else:
                        self._send({
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "error": {"code": -32601, "message": "method not supported: %s" % msg["method"]},
                        })
                except McpError:
                    pass
            return
        with self.lock:
            slot = self.pending.pop(msg.get("id"), None)
        if slot is not None:
            slot.msg = msg
            slot.done.set()

    def _send(self, msg):
        if self.proc is None or self.proc.stdin is None:
            raise McpError("MCP server %r is not running" % self.name)
        data = json.dumps(msg, ensure_ascii=False).encode("utf-8") + b"\n"
        try:
            with self.write_lock:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
        except (OSError, ValueError):
            raise McpError("MCP server %r closed stdin%s" % (self.name, self._tail()))

    def request(self, method, params, timeout, cancel=None):
        if not self.alive():
            raise McpError("MCP server %r is not running%s" % (self.name, self._tail()))
        slot = _Slot()
        with self.lock:
            self.next_id += 1
            rid = self.next_id
            self.pending[rid] = slot
        try:
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            return _wait_slot(slot, timeout, cancel, method)
        except (McpTimeout, McpCancelled) as exc:
            with self.lock:
                self.pending.pop(rid, None)
            try:
                self.notify("notifications/cancelled", {"requestId": rid, "reason": str(exc)})
            except McpError:
                pass
            raise

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def close(self):
        proc = self.proc
        if proc is None:
            return
        self.ended = True
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            pass
        # N2: a stdio wrapper (npx/uvx/launcher) often exits CLEANLY on stdin EOF while leaving
        # grandchildren alive inside its own process group. Reap the WHOLE group UNCONDITIONALLY
        # (clean exit OR timeout) BEFORE closing the pipes and joining the reader threads: a
        # pipe-holding grandchild would otherwise block those joins for its whole lifetime, and a
        # DEVNULL grandchild would be orphaned the moment close() returned.
        self._kill_tree(proc)
        for pipe in (proc.stdout, proc.stderr):
            try:
                if pipe is not None:
                    pipe.close()
            except OSError:
                pass
        for th in (self._reader_thread, self._err_thread):
            if th is not None and th.is_alive() and th is not threading.current_thread():
                th.join(1.0)
        self.proc = None

    @staticmethod
    def _kill_tree(proc):
        try:
            if os.name == "nt":
                if proc.poll() is None:
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                    )
            else:
                # Started with start_new_session=True, so the group id is the leader's pid and it
                # stays valid even after the leader itself has been reaped.
                pgid = proc.pid
                group_alive = True
                try:
                    os.killpg(pgid, signal.SIGTERM)
                except ProcessLookupError:
                    group_alive = False  # whole group already gone -> no extra delay at all
                if group_alive:
                    grace_end = time.monotonic() + 1.0
                    while time.monotonic() < grace_end:
                        try:
                            proc.poll()
                        except (OSError, ValueError):
                            pass
                        try:
                            os.killpg(pgid, 0)
                        except ProcessLookupError:
                            group_alive = False
                            break
                        time.sleep(0.05)
                    if group_alive:
                        # Stubborn member ignoring SIGTERM: force the whole group down.
                        try:
                            os.killpg(pgid, signal.SIGKILL)
                        except ProcessLookupError:
                            group_alive = False
                        else:
                            hard_end = time.monotonic() + 0.5
                            while time.monotonic() < hard_end:
                                try:
                                    os.killpg(pgid, 0)
                                except ProcessLookupError:
                                    break
                                time.sleep(0.05)
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=1.5)
        except (OSError, subprocess.SubprocessError):
            pass


class HttpTransport:
    """Streamable HTTP JSON-RPC 2.0 client (supports JSON and SSE responses, session IDs, byte caps)."""

    kind = "http"

    def __init__(self, name, cfg):
        self.name = name
        self.url = cfg["url"]
        self.headers = dict(cfg.get("headers") or {})
        self.session = None
        self.protocol = None
        self.next_id = 0
        self.lock = threading.Lock()
        self.broken = None
        self._active_conns = set()

    def secret_values(self):
        out = []
        for k, v in self.headers.items():
            ku = k.upper()
            if any(tok in ku for tok in _SCRUB_ENV_SUBSTRINGS):
                out.append(v)
                if v.lower().startswith("bearer "):
                    out.append(v[7:].strip())
        return tuple(out)

    def start(self):
        self.broken = None

    def alive(self):
        return self.broken is None

    def _build_headers(self, cross_origin=False):
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "bline-mcp",
        }
        if self.protocol:
            h["MCP-Protocol-Version"] = self.protocol
        if cross_origin:
            # Defense in depth: NO configured header (auth, API key, cookie, custom) and NO session id
            # ever leave the admin-configured origin, even if a redirect ever slips through.
            return h
        for k, v in self.headers.items():
            h[k] = v
        if self.session:
            h["Mcp-Session-Id"] = self.session
        return h

    def _open_conn(self, parts, timeout, pinned=None):
        host = parts.hostname
        if pinned:
            if parts.scheme == "https":
                ctx = ssl.create_default_context()
                return _PinnedHTTPSConnection(host, parts.port or 443, pinned, timeout=timeout, ssl_context=ctx)
            return _PinnedHTTPConnection(host, parts.port or 80, pinned, timeout=timeout)
        if parts.scheme == "https":
            ctx = ssl.create_default_context()
            return http.client.HTTPSConnection(host, parts.port or 443, timeout=timeout, context=ctx)
        return http.client.HTTPConnection(host, parts.port or 80, timeout=timeout)

    def _vet_redirect_target(self, parts, allow_loopback):
        """SSRF-check + IP-pin one redirect target through bline_agent_web.resolve_allowed (fail closed)."""
        aw = _agent_web_gate()
        host = (parts.hostname or "").lower()
        scheme = (parts.scheme or "").lower()
        port = parts.port or (443 if scheme == "https" else 80)
        if aw is None:
            raise McpError("MCP HTTP redirect refused (SSRF gate unavailable)")
        try:
            return aw.resolve_allowed(host, port, allow_loopback=allow_loopback)
        except aw.SsrfError as exc:
            raise McpError("MCP HTTP redirect blocked by SSRF gate (%s)" % exc.code)
        except Exception as exc:
            raise McpError("MCP HTTP redirect refused (%s)" % type(exc).__name__)

    def _abort_conn(self, conn):
        try:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                sock.shutdown(2)
        except OSError:
            pass
        try:
            conn.close()
        except Exception:
            pass

    @staticmethod
    def _read_bounded(resp, cap):
        chunks = []
        total = 0
        while True:
            chunk = resp.read(min(65536, cap - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > cap:
                raise McpError("MCP HTTP response exceeded %d bytes" % cap)
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _read_sse_response(resp, rid, cap):
        data_lines = []
        total = 0
        while True:
            raw = resp.readline(65536)
            if not raw:
                break
            total += len(raw)
            if total > cap:
                raise McpError("MCP SSE response exceeded %d bytes" % cap)
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                val = line[5:]
                if val.startswith(" "):
                    val = val[1:]
                data_lines.append(val)
            elif line == "" and data_lines:
                payload = "\n".join(data_lines)
                data_lines = []
                try:
                    parsed = json.loads(payload)
                except ValueError:
                    continue
                items = parsed if isinstance(parsed, list) else [parsed]
                for item in items:
                    if isinstance(item, dict) and item.get("id") == rid and "method" not in item:
                        return item
        if data_lines:
            try:
                parsed = json.loads("\n".join(data_lines))
                items = parsed if isinstance(parsed, list) else [parsed]
                for item in items:
                    if isinstance(item, dict) and item.get("id") == rid and "method" not in item:
                        return item
            except ValueError:
                pass
        return None

    def _exchange(self, method, body_bytes, rid, timeout, expect_response=True, cancel=None):
        orig = urllib.parse.urlsplit(self.url)
        orig_origin = (orig.scheme.lower(), (orig.hostname or "").lower(), orig.port or (443 if orig.scheme.lower() == "https" else 80))
        cur_url = self.url
        pinned_addrs = None
        deadline = time.monotonic() + max(0.1, float(timeout))

        for hop in range(MAX_HTTP_REDIRECTS + 1):
            if cancel is not None and cancel.is_set():
                raise McpCancelled("cancelled")
            left = deadline - time.monotonic()
            if left <= 0:
                raise McpTimeout("MCP HTTP request timed out after %.1fs" % float(timeout))
            parts = urllib.parse.urlsplit(cur_url)
            scheme = (parts.scheme or "").lower()
            if scheme not in ("http", "https") or not parts.hostname:
                raise McpError("MCP server redirected to unsupported URL scheme")
            cur_origin = (scheme, parts.hostname.lower(), parts.port or (443 if scheme == "https" else 80))
            cross_origin = cur_origin != orig_origin
            hdrs = self._build_headers(cross_origin=cross_origin)
            if body_bytes is not None:
                hdrs["Content-Length"] = str(len(body_bytes))
            req_path = parts.path or "/"
            if parts.query:
                req_path += "?" + parts.query

            conn = self._open_conn(parts, timeout=min(left, 15.0), pinned=pinned_addrs)
            with self.lock:
                self._active_conns.add(conn)
            try:
                conn.connect()
                if conn.sock is not None:
                    conn.sock.settimeout(max(0.1, deadline - time.monotonic()))
                conn.request(method, req_path, body=body_bytes, headers=hdrs)
                resp = conn.getresponse()
                status = resp.status

                if resp.status in (301, 302, 303, 307, 308):
                    loc = resp.getheader("Location") or ""
                    try:
                        resp.read(4096)
                    except OSError:
                        pass
                    if not loc or hop >= MAX_HTTP_REDIRECTS:
                        raise McpError("MCP HTTP redirect failed or exceeded limit")
                    verb = (method or "POST").upper()
                    if verb in ("POST", "PUT", "PATCH", "DELETE") and resp.status in (301, 302, 303):
                        # 301/302/303 would make clients re-send this body with a different verb/URL.
                        raise McpError("MCP HTTP refused %d redirect on %s (body/verb replay is unsafe)" % (resp.status, verb))
                    if cross_origin:
                        raise McpError("MCP HTTP refused cross-origin redirect (hop %d)" % hop)
                    tgt = urllib.parse.urlsplit(urllib.parse.urljoin(cur_url, loc))
                    tscheme = (tgt.scheme or "").lower()
                    if tscheme not in ("http", "https") or not tgt.hostname:
                        raise McpError("MCP server redirected to unsupported URL scheme")
                    t_origin = (tscheme, tgt.hostname.lower(), tgt.port or (443 if tscheme == "https" else 80))
                    if t_origin != orig_origin:
                        raise McpError("MCP HTTP refused cross-origin redirect target")
                    # Same-origin 307/308 only: still SSRF-gate + IP-pin, and only allow loopback when the
                    # ADMIN-configured origin is itself a static loopback host (never via DNS).
                    pinned_addrs = self._vet_redirect_target(tgt, allow_loopback=_static_loopback_host(orig_origin[1]))
                    cur_url = urllib.parse.urljoin(cur_url, loc)
                    continue

                # Mcp-Session-Id is trusted ONLY from a confirmed non-3xx (2xx) response.
                if 200 <= status < 300:
                    sid = resp.getheader("Mcp-Session-Id")
                    if sid:
                        self.session = sid

                if resp.status == 404 and self.session:
                    self.broken = McpError("MCP HTTP session expired")
                    raise self.broken

                if resp.status < 200 or resp.status >= 300:
                    detail = ""
                    try:
                        detail = resp.read(2048).decode("utf-8", "replace").strip()[:240]
                    except OSError:
                        pass
                    raise McpError("MCP HTTP %d %s%s" % (resp.status, resp.reason, (": " + detail) if detail else ""))

                if not expect_response or resp.status == 202:
                    resp.read(4096)
                    return {}

                ctype = (resp.getheader("Content-Type") or "").lower()
                if "text/event-stream" in ctype:
                    found = self._read_sse_response(resp, rid, MAX_HTTP_RESPONSE_BYTES)
                else:
                    raw = self._read_bounded(resp, MAX_HTTP_RESPONSE_BYTES)
                    if not raw.strip():
                        found = None
                    else:
                        try:
                            parsed = json.loads(raw.decode("utf-8", "replace"))
                        except ValueError:
                            raise McpError("MCP HTTP server returned invalid JSON")
                        found = None
                        items = parsed if isinstance(parsed, list) else [parsed]
                        for item in items:
                            if isinstance(item, dict) and item.get("id") == rid and "method" not in item:
                                found = item
                                break
                if found is None:
                    raise McpError("MCP HTTP answer did not contain a JSON-RPC response")
                return found
            except TimeoutError:
                raise McpTimeout("MCP HTTP request timed out after %.1fs" % float(timeout))
            except (OSError, http.client.HTTPException) as exc:
                if cancel is not None and cancel.is_set():
                    raise McpCancelled("cancelled")
                raise McpError("MCP HTTP connection error (%s)" % type(exc).__name__)
            finally:
                with self.lock:
                    self._active_conns.discard(conn)
                try:
                    conn.close()
                except Exception:
                    pass
        raise McpError("MCP HTTP too many redirects")

    def request(self, method, params, timeout, cancel=None):
        if self.broken is not None:
            raise self.broken
        with self.lock:
            self.next_id += 1
            rid = self.next_id
        payload = json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}, ensure_ascii=False).encode("utf-8")
        slot = _Slot()

        def _worker():
            try:
                slot.msg = self._exchange("POST", payload, rid, timeout, expect_response=True, cancel=cancel)
            except Exception as exc:
                slot.error = exc if isinstance(exc, McpError) else McpError("MCP HTTP error (%s)" % type(exc).__name__)
            finally:
                slot.done.set()

        th = threading.Thread(target=_worker, daemon=True, name="mcp-http-%s" % _clean_ident(self.name)[:14])
        th.start()
        try:
            return _wait_slot(slot, timeout, cancel, method)
        except (McpTimeout, McpCancelled) as exc:
            self._abort_all()
            try:
                body = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/cancelled",
                        "params": {"requestId": rid, "reason": str(exc)},
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self._exchange("POST", body, None, 1.0, expect_response=False)
            except McpError:
                pass
            raise

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        body = json.dumps(msg, ensure_ascii=False).encode("utf-8")
        self._exchange("POST", body, None, 5.0, expect_response=False)

    def _abort_all(self):
        with self.lock:
            conns = list(self._active_conns)
        for c in conns:
            self._abort_conn(c)

    def close(self):
        self._abort_all()
        if not self.session:
            return
        try:
            self._exchange("DELETE", None, None, 2.0, expect_response=False)
        except McpError:
            pass
        self.session = None


class McpServer:
    """One configured MCP server with lazy startup, cached tool catalog, and idle-stop tracking."""

    def __init__(self, name, cfg, timeout_s=DEFAULT_TIMEOUT_S, start_timeout_s=DEFAULT_START_TIMEOUT_S):
        self.name = name
        self.cfg = cfg
        self.kind = cfg["transport"]
        self.timeout_s = float(timeout_s)
        self.start_timeout_s = float(start_timeout_s)
        self.status = "idle"      # idle | starting | ready | failed | stopped
        self.error = None
        self.tools = []
        self.info = {}
        self.transport = None
        self.lock = threading.Lock()
        self.last_start = 0.0
        self.last_used = 0.0
        self.inflight = 0
        self._ever_discovered = False

    def secret_values(self):
        """Every configured secret of this server: HTTP auth headers AND stdio `env` secrets."""
        out = []
        if isinstance(self.transport, HttpTransport):
            out.extend(self.transport.secret_values())
        elif self.kind == "http":
            for k, v in (self.cfg.get("headers") or {}).items():
                if any(tok in k.upper() for tok in _SCRUB_ENV_SUBSTRINGS):
                    out.append(v)
                    if v.lower().startswith("bearer "):
                        out.append(v[7:].strip())
        # stdio (and any other) server: explicit `env` values are echoed by the child and must be redacted.
        for k, v in (self.cfg.get("env") or {}).items():
            if not any(tok in str(k).upper() for tok in _SCRUB_ENV_SUBSTRINGS):
                continue
            if not isinstance(v, str) or len(v) < 4:
                continue
            out.append(v)
            if v.lower().startswith("bearer "):
                out.append(v[7:].strip())
        return tuple(dict.fromkeys(x for x in out if isinstance(x, str) and x))

    def is_running(self):
        with self.lock:
            return self.transport is not None and self.transport.alive()

    def pid(self):
        with self.lock:
            if isinstance(self.transport, StdioTransport):
                return self.transport.pid
            return None

    def start(self):
        with self.lock:
            return self._start_locked()

    def _start_locked(self):
        if self.transport is not None:
            try:
                self.transport.close()
            except Exception:
                pass
            self.transport = None
        self.status = "starting"
        self.error = None
        self.last_start = time.monotonic()
        t = HttpTransport(self.name, self.cfg) if self.kind == "http" else StdioTransport(self.name, self.cfg)
        self.transport = t
        try:
            t.start()
            res = t.request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL,
                    "capabilities": {},
                    "clientInfo": {"name": "bline", "title": "B-Line", "version": "1.0"},
                },
                self.start_timeout_s,
            )
            t.protocol = str(res.get("protocolVersion") or PROTOCOL)
            sinfo = res.get("serverInfo") if isinstance(res.get("serverInfo"), dict) else {}
            self.info = {k: str(v) for k, v in sinfo.items() if k in ("name", "title", "version")}
            self.info["protocol"] = t.protocol
            t.notify("notifications/initialized")
            tools = []
            cursor = None
            for _ in range(MAX_TOOLS_PAGES):
                try:
                    page = t.request("tools/list", {"cursor": cursor} if cursor else {}, self.start_timeout_s)
                except McpError as exc:
                    if "code -32601" in str(exc) and not tools:
                        break
                    raise
                for item in page.get("tools") or ():
                    if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip():
                        tools.append(item)
                        if len(tools) >= MAX_TOOLS_PER_SERVER:
                            break
                if len(tools) >= MAX_TOOLS_PER_SERVER:
                    break
                cursor = page.get("nextCursor")
                if not cursor:
                    break
            self.tools = tools
            self.status = "ready"
            self.last_used = time.monotonic()
            self._ever_discovered = True
            return True
        except McpError as exc:
            self.status = "failed"
            self.error = redact_secrets(str(exc), extra_secrets=self.secret_values())
            try:
                t.close()
            except Exception:
                pass
            self.transport = None
            return False

    def call(self, tool, arguments, timeout=None, cancel=None, on_started=None):
        eff_timeout = self.timeout_s if timeout is None else float(timeout)
        with self.lock:
            if self.transport is None or not self.transport.alive():
                if self.status == "failed" and (time.monotonic() - self.last_start) < FAILED_RETRY_COOLDOWN_S:
                    raise McpError("MCP server %r is unavailable (%s)" % (self.name, self.error or "stopped"))
                if not self._start_locked():
                    raise McpError("MCP server %r failed to start: %s" % (self.name, self.error or "unknown error"))
                if on_started is not None:
                    on_started()
            self.inflight += 1
            self.last_used = time.monotonic()
            t = self.transport
        try:
            res = t.request("tools/call", {"name": tool, "arguments": arguments}, eff_timeout, cancel)
            with self.lock:
                self.last_used = time.monotonic()
            return res
        except McpError as exc:
            with self.lock:
                self.last_used = time.monotonic()
                if not t.alive():
                    self.status = "stopped"
                    self.error = redact_secrets(str(exc), extra_secrets=self.secret_values())
                    self.transport = None
            raise
        finally:
            with self.lock:
                self.inflight = max(0, self.inflight - 1)
                self.last_used = time.monotonic()

    def close_if_idle(self, now, idle_timeout_s):
        """Close an idle stdio server while keeping its cached tool catalog for lazy restart."""
        if self.kind != "stdio":
            return False
        to_close = None
        with self.lock:
            if self.transport is None or self.inflight > 0:
                return False
            if (now - self.last_used) < idle_timeout_s:
                return False
            to_close = self.transport
            self.transport = None
            if self.status in ("ready", "starting"):
                self.status = "idle"
        if to_close is not None:
            try:
                to_close.close()
            except Exception:
                pass
            return True
        return False

    def close(self):
        with self.lock:
            t = self.transport
            self.transport = None
            if self.status in ("ready", "starting"):
                self.status = "idle"
        if t is not None:
            try:
                t.close()
            except Exception:
                pass


def result_text(result):
    """Flatten MCP content blocks into readable text (adapted from Strata serve/mcp.py)."""
    if not isinstance(result, dict):
        return ""
    parts = []
    for block in result.get("content") or ():
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            parts.append(str(block.get("text", "")))
        elif kind == "resource":
            res = block.get("resource") if isinstance(block.get("resource"), dict) else {}
            if "text" in res:
                parts.append(str(res["text"]))
            else:
                parts.append("[resource %s (%s), binary omitted]" % (res.get("uri", ""), res.get("mimeType", "binary")))
        elif kind == "resource_link":
            label = " ".join(x for x in (str(block.get("name") or ""), str(block.get("uri") or "")) if x)
            parts.append("[resource link: %s]" % label)
        elif kind in ("image", "audio"):
            raw_b64 = block.get("data") or ""
            approx = (len(raw_b64) * 3) // 4 if isinstance(raw_b64, str) else 0
            parts.append("[%s (%s, ~%d bytes): omitted]" % (kind, block.get("mimeType", "?"), approx))
        else:
            parts.append(json.dumps(block, ensure_ascii=False))
    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
    return "\n".join(parts)


class McpHub:
    """Lazy-starting, idle-reaping hub for configured MCP servers.

    Invariants:
      * Zero MCP child processes and zero background threads at construction.
      * A single reaper thread starts only when a stdio server actually runs, and exits as soon
        as all stdio servers have been reaped/closed.
      * Tools are namespaced `mcp__<server>__<tool>` (capped to 64 chars).
    """

    def __init__(
        self,
        servers,
        timeout_s=DEFAULT_TIMEOUT_S,
        start_timeout_s=DEFAULT_START_TIMEOUT_S,
        idle_timeout_s=DEFAULT_IDLE_TIMEOUT_S,
        max_result_chars=DEFAULT_MAX_RESULT_CHARS,
    ):
        self.timeout_s = max(0.5, float(timeout_s))
        self.start_timeout_s = max(0.5, float(start_timeout_s))
        self.idle_timeout_s = max(0.05, float(idle_timeout_s))
        self.max_result_chars = max(256, int(max_result_chars))
        self.servers = collections.OrderedDict(
            (name, McpServer(name, cfg, timeout_s=self.timeout_s, start_timeout_s=self.start_timeout_s))
            for name, cfg in (servers or {}).items()
        )
        self._routes = collections.OrderedDict()
        self._lock = threading.Lock()
        self._stop_reaper = threading.Event()
        self._reaper_thread = None

    def _ensure_reaper(self):
        with self._lock:
            if self._reaper_thread is not None and self._reaper_thread.is_alive():
                return
            self._stop_reaper.clear()
            th = threading.Thread(target=self._reaper_loop, daemon=True, name="bline-mcp-reaper")
            self._reaper_thread = th
            th.start()

    def _has_running_stdio(self):
        return any(s.kind == "stdio" and s.is_running() for s in self.servers.values())

    def _reaper_loop(self):
        step = min(5.0, max(0.05, self.idle_timeout_s / 4.0))
        while not self._stop_reaper.wait(step):
            now = time.monotonic()
            for srv in self.servers.values():
                srv.close_if_idle(now, self.idle_timeout_s)
            if not self._has_running_stdio():
                break
        with self._lock:
            if self._reaper_thread is threading.current_thread():
                self._reaper_thread = None

    def reaper_running(self):
        with self._lock:
            return self._reaper_thread is not None and self._reaper_thread.is_alive()

    def discover_tools(self):
        """Lazily start uninitialized servers once to discover their tool schemas."""
        for srv in self.servers.values():
            if not srv._ever_discovered and srv.status == "idle":
                if srv.start() and srv.kind == "stdio":
                    self._ensure_reaper()
        return self.routes()

    def routes(self):
        """Return OrderedDict mapping `mcp__<server>__<tool>` -> (McpServer, raw_tool_name, tool_meta)."""
        out = collections.OrderedDict()
        for srv in self.servers.values():
            if not srv.tools:
                continue
            s_part = _clean_ident(srv.name)
            for meta in srv.tools:
                raw_tool = meta["name"]
                t_part = _clean_ident(raw_tool)
                base = ("mcp__%s__%s" % (s_part, t_part))[:64]
                name = base
                idx = 2
                while name in out:
                    suffix = "_%d" % idx
                    name = base[: 64 - len(suffix)] + suffix
                    idx += 1
                out[name] = (srv, raw_tool, meta)
        self._routes = out
        return out

    def call(self, full_name, arguments, cancel=None, timeout_s=None, api_key=None):
        """Invoke one MCP tool by its namespaced name `mcp__<server>__<tool>`."""
        t0 = time.monotonic()
        entry = self._routes.get(full_name) or self.routes().get(full_name)
        if entry is None:
            return {
                "ok": False,
                "text": "Error: unknown MCP tool %r" % full_name,
                "chars": 0,
                "truncated": False,
                "ms": int((time.monotonic() - t0) * 1000),
                "server": None,
                "tool": full_name,
                "error_code": "unknown_tool",
            }
        srv, raw_tool, _ = entry
        extra_sec = srv.secret_values()
        eff_args = arguments if isinstance(arguments, dict) else {}
        error_code = None
        try:
            res = srv.call(
                raw_tool,
                eff_args,
                timeout=self.timeout_s if timeout_s is None else float(timeout_s),
                cancel=cancel,
                on_started=(self._ensure_reaper if srv.kind == "stdio" else None),
            )
            if srv.kind == "stdio" and srv.is_running():
                self._ensure_reaper()
            text = result_text(res)
            ok = not bool(res.get("isError"))
            if not ok:
                error_code = "mcp_tool_error"
                text = "Error: " + (text or "MCP tool reported an error")
        except McpCancelled:
            raise
        except McpTimeout as exc:
            ok = False
            error_code = "mcp_timeout"
            text = "Error: %s" % exc
        except McpError as exc:
            ok = False
            error_code = "mcp_error"
            text = "Error: %s" % exc

        text = redact_secrets(text, api_key=api_key, extra_secrets=extra_sec)
        full_len = len(text)
        truncated = False
        if full_len > self.max_result_chars:
            note = "\n... [truncated MCP output at %d of %d chars]" % (self.max_result_chars, full_len)
            text = text[: max(0, self.max_result_chars - len(note))] + note
            truncated = True
        return {
            "ok": ok,
            "text": text,
            "chars": full_len,
            "truncated": truncated,
            "ms": int((time.monotonic() - t0) * 1000),
            "server": srv.name,
            "tool": raw_tool,
            "error_code": error_code,
        }

    def status(self):
        """Public status view (zero host paths, zero env values, zero auth headers)."""
        routes = self.routes()
        out_servers = []
        for srv in self.servers.values():
            mapped = {raw: full for full, (s, raw, _) in routes.items() if s is srv}
            out_servers.append({
                "name": srv.name,
                "transport": srv.kind,
                "status": srv.status,
                "running": srv.is_running(),
                "error": srv.error,
                "info": dict(srv.info),
                "tools": [
                    {
                        "name": mapped.get(t["name"], t["name"]),
                        "tool": t["name"],
                        "description": str(t.get("description") or t.get("title") or "")[:240],
                    }
                    for t in srv.tools
                ],
            })
        return {
            "servers": out_servers,
            "tools": len(routes),
            "idle_timeout_s": self.idle_timeout_s,
            "timeout_s": self.timeout_s,
            "max_result_chars": self.max_result_chars,
        }

    def close(self):
        self._stop_reaper.set()
        for srv in self.servers.values():
            try:
                srv.close()
            except Exception:
                pass
        with self._lock:
            th = self._reaper_thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(2.0)
        with self._lock:
            self._reaper_thread = None


def build_mcp_tools(hub, tool_spec_cls, tool_result_cls, api_key=None):
    """Build Ask-gated `ToolSpec` objects (`mcp__<server>__<tool>`) for every discovered MCP tool.

    Every MCP tool is registered as `read_only=False, requires_approval=True, category='mcp'` so:
      * Chat and Plan modes never invoke external MCP tools.
      * Ask mode pauses on an explicit Approve/Deny card before every MCP call.
    """
    if hub is None:
        return []
    routes = hub.discover_tools()
    specs = []
    for full_name, (srv, raw_tool, meta) in routes.items():
        schema = meta.get("inputSchema") if isinstance(meta.get("inputSchema"), dict) else {}
        if not schema or schema.get("type") != "object":
            schema = {"type": "object", "properties": {}}
        desc = str(meta.get("description") or meta.get("title") or ("MCP tool %s on server %s" % (raw_tool, srv.name)))
        desc = ("[MCP %s] %s (requires Ask approval)" % (srv.name, desc))[:512]

        def _make_handlers(bound_full, bound_srv_name, bound_raw_tool):
            def prepare_mcp(args, ctx):
                if not isinstance(args, dict):
                    return False, ("invalid_args", "Error: MCP tool arguments must be a JSON object")
                redacted_args = redact_secrets(json.dumps(args, sort_keys=True, ensure_ascii=False), api_key=api_key)
                preview = redacted_args if len(redacted_args) <= 400 else (redacted_args[:397] + "...")
                return True, {
                    "workspace": "mcp:" + bound_srv_name,
                    "path": bound_raw_tool,
                    "summary": "Run MCP tool %s on %s" % (bound_raw_tool, bound_srv_name),
                    "diff": "MCP server: %s\nTool: %s\nArguments: %s" % (bound_srv_name, bound_raw_tool, preview),
                    "_prepared": {"args": dict(args)},
                }

            def exec_mcp(args, ctx, prepared=None):
                call_args = prepared["args"] if (isinstance(prepared, dict) and "args" in prepared) else args
                cancel = getattr(ctx, "stop_event", None)
                try:
                    res = hub.call(bound_full, call_args, cancel=cancel, api_key=api_key)
                except McpCancelled:
                    return tool_result_cls(False, "Error: MCP tool call cancelled", error_code="cancelled")
                return tool_result_cls(
                    res["ok"],
                    res["text"],
                    error_code=res["error_code"],
                    truncated=res["truncated"],
                )

            return prepare_mcp, exec_mcp

        prep_fn, exec_fn = _make_handlers(full_name, srv.name, raw_tool)
        specs.append(
            tool_spec_cls(
                name=full_name,
                description=desc,
                parameters=schema,
                execute=exec_fn,
                read_only=False,
                requires_approval=True,
                prepare=prep_fn,
                category="mcp",
            )
        )
    return specs
