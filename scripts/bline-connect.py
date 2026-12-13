#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
"""bline-connect.py - one command that wires your coding tools to this B-Line install.

Run it through the ctl script:  scripts/bline-ctl.sh connect [list|codex|opencode|continue|cline|aider|openwebui]
                               [--dry-run|--write|--check] [--target PATH] [--bline-home DIR] [--json]

It reads $BLINE_HOME/layout (the same key=value / "copy ..." / "router ..." grammar as bline-ctl.sh and
bline-doctor.py), resolves the base URL, the served model ID and the API key file, and then either prints the
exact snippet + launch command for a tool (--dry-run, the default), edits that tool's config file for you
(--write, file-backed tools only), or talks to the running server to prove the setup works (--check).

SECURITY: the API key is read into memory only, in --check mode, and is NEVER printed, logged, put in a URL,
written into a generated config file, or emitted in --json output. Generated configs reference the key by
name only (env_key = "BLINE_API_KEY", "{env:BLINE_API_KEY}", ${{ secrets.BLINE_API_KEY }}) or by a shell
command that reads the key file at launch time ($(cat <keyfile>), shell-quoted). --write backs up an existing file
(<target>.bak-<YYYYMMDDTHHMMSSZ>) and then replaces it atomically, refuses a symlink target, and never
silently clobbers a corrupt opencode.json.
--check talks to B-Line through an opener that ignores HTTP_PROXY/http_proxy/HTTPS_PROXY/https_proxy and
refuses every 3xx redirect, so a Bearer key can never reach a proxy or a redirect target.

Pure Python 3 standard library, works under `python3 -I`, writes no bytecode.
Exit codes: 0 done/healthy | 1 a --write or --check step failed | 2 bad arguments or a refused write.
"""
import argparse
import http.client
import json
import os
import re
import shlex
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.request

sys.dont_write_bytecode = True

CREDIT = "B-Line, built on Niluthon's Xenithium"
BEGIN = "# --- bline-connect begin ---"
END = "# --- bline-connect end ---"
DEFAULT_PORT = "8000"
DEFAULT_MODEL = "qwen4-35b-a3b"
MODELS_BY_KIND = {"qwen38": "qwen38-flash-next-w4a16-intel", "qwen4": "qwen4-35b-a3b"}
FILE_TOOLS = ("codex", "opencode", "continue")
UI_TOOLS = ("cline", "aider", "openwebui")
TOOL_ORDER = FILE_TOOLS + UI_TOOLS
HTTP_TIMEOUT = 5


class Refused(Exception):
    """A safe-to-show refusal: printed as one plain line, exit 2."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every 3xx instead of following it.

    A redirect target is never the B-Line front door, so following one would hand the Authorization header to
    whatever server the redirect names. Raising HTTPError here keeps the status visible to the caller and the
    key at home.
    """

    def _refuse(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_302 = http_error_303 = http_error_307 = http_error_308 = _refuse


# An opener with NO proxy (HTTP_PROXY/http_proxy/HTTPS_PROXY/https_proxy are ignored) and NO redirects.
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def _reach(host):
    return "127.0.0.1" if host in ("0.0.0.0", "localhost", "", None) else host


def read_layout(path):
    """$BLINE_HOME/layout -> {"has": bool, "copies": [[name, cards, port, ...]], "router_port": str, key=value...}."""
    lay = {"has": False, "copies": [], "router_port": ""}
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        lay["has"] = bool(text.strip())
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if parts[0] == "copy" and len(parts) >= 2:
                lay["copies"].append(parts[1:])
            elif parts[0] == "router" and len(parts) >= 2:
                lay["router_port"] = parts[1]
            elif "=" in line:
                k, v = line.split("=", 1)
                lay[k.strip()] = v.strip()
    except OSError:
        lay["has"] = False
    return lay


def resolve(bline_home):
    """The three values every client needs, from the layout (or clean defaults when there is none)."""
    lay = read_layout(os.path.join(bline_home, "layout"))
    notes = []
    if not lay["has"]:
        notes.append("no %s/layout: using the defaults below (run scripts/install.sh to fill them in)" % bline_home)
    host = _reach(lay.get("host"))
    port = ""
    source = "default"
    if lay.get("router_port", "").isdigit():
        port, source = lay["router_port"], "router"
    elif str(lay.get("port") or "").isdigit():
        port, source = str(lay["port"]), "port"
    else:
        for c in lay.get("copies") or []:
            if len(c) >= 3 and str(c[2]).isdigit():
                port, source = str(c[2]), "copy"
                break
    if not port:
        port = DEFAULT_PORT
    model = (lay.get("served_name") or "").strip()
    if model:
        model_source = "served_name"
    else:
        kind = (lay.get("model_kind") or "qwen4").strip() or "qwen4"
        model = MODELS_BY_KIND.get(kind, DEFAULT_MODEL)
        model_source = "model_kind=%s default" % kind
    keyfile = (lay.get("keyfile") or "").strip() or os.path.join(bline_home, "api-key")
    # An IPv6 host needs [brackets] in a URL: "http://::1:8123" is not a parseable URL.
    url_host = "[%s]" % host if (":" in host and not host.startswith("[")) else host
    return {
        "host": host,
        "port": port,
        "port_source": source,
        "base_root": "http://%s:%s" % (url_host, port),
        "base_url": "http://%s:%s/v1" % (url_host, port),
        "model": model,
        "model_source": model_source,
        "model_kind": (lay.get("model_kind") or "qwen4").strip() or "qwen4",
        "keyfile": keyfile,
        "has_layout": lay["has"],
        "notes": notes,
    }


def _read_file(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise Refused("cannot read %s: %s" % (path, exc.strerror or exc))


def _key_cmd(keyfile):
    """A shell fragment that reads the key file at launch time. The key never appears here, only the path.

    shlex.quote keeps a path with a quote or a space in it working in the printed launch command.
    """
    return "$(cat %s)" % shlex.quote(keyfile)


def _export_cmd(keyfile, var="BLINE_API_KEY"):
    return "%s=\"%s\"" % (var, _key_cmd(keyfile))


# --- generated snippets (one per tool; none of them can contain the key) ---

def codex_block(cfg):
    return "\n".join([
        BEGIN,
        "[model_providers.bline]",
        'name = "B-Line (local)"',
        'base_url = "%s"' % cfg["base_url"],
        'env_key = "BLINE_API_KEY"',
        'wire_api = "responses"',
        "",
        "[profiles.bline]",
        'model_provider = "bline"',
        'model = "%s"' % cfg["model"],
        END,
    ]) + "\n"


def codex_launch(cfg):
    return "%s codex --profile bline" % _export_cmd(cfg["keyfile"])


def opencode_block(cfg):
    return {
        "npm": "@ai-sdk/openai-compatible",
        "name": "B-Line (local)",
        "options": {"baseURL": cfg["base_url"], "apiKey": "{env:BLINE_API_KEY}"},
        "models": {cfg["model"]: {"name": "B-Line (%s)" % cfg["model"]}},
    }


def opencode_merge(existing_text, cfg):
    """Merge provider.bline into an existing opencode.json, keeping every other key and provider.

    A corrupt or non-object existing file is a hard error: bline-connect never clobbers a file it cannot parse.
    """
    if existing_text.strip():
        try:
            data = json.loads(existing_text)
        except ValueError as exc:
            raise Refused("the existing opencode.json is not valid JSON (%s); fix it first, bline-connect "
                          "refuses to overwrite it" % exc)
        if not isinstance(data, dict):
            raise Refused("the existing opencode.json is not a JSON object; fix it first, bline-connect "
                          "refuses to overwrite it")
        prov = data.get("provider")
        if prov is not None and not isinstance(prov, dict):
            raise Refused("the existing opencode.json has a non-object \"provider\"; fix it first, bline-connect "
                          "refuses to overwrite it")
    else:
        data = {}
        prov = {}
    # A file with no "provider" key at all (e.g. {"theme": "dark"}) leaves prov as None: start from an empty dict.
    merged = dict(prov or {})
    merged["bline"] = opencode_block(cfg)
    data["provider"] = merged
    if not str(data.get("model") or "").strip():
        data["model"] = "bline/%s" % cfg["model"]
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def opencode_launch(cfg):
    return "%s opencode" % _export_cmd(cfg["keyfile"])


def continue_block(cfg, indent="  "):
    """The managed block. Every line inside it is prefixed by `indent`, so the block can sit under a top-level
    `models:` list written at 0-space or 2-space indentation (an empty indent yields the 0-space form)."""
    return "\n".join([
        BEGIN,
        indent + "- name: B-Line %s" % cfg["model"],
        indent + "  provider: openai",
        indent + "  model: %s" % cfg["model"],
        indent + "  apiBase: %s" % cfg["base_url"],
        indent + "  apiKey: ${{ secrets.BLINE_API_KEY }}",
        indent + "  roles:",
        indent + "    - chat",
        indent + "    - edit",
        indent + "    - apply",
        END,
    ]) + "\n"


def _detect_list_indent(lines, start_idx):
    """The indentation a `models:` list uses below line start_idx: "" for a 0-space list, the exact leading
    whitespace for an indented one, "  " when the next line is another top-level key or the file ends."""
    for line in lines[start_idx:]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith("- ") or line == "-":
            return ""
        m = re.match(r"^(\s+)-(?:\s|$)", line)
        if m:
            return m.group(1)
        return "  "
    return "  "


def continue_merge(existing_text, cfg):
    """Insert the managed model entry under the top-level `models:` key of config.yaml (or create the file).

    Only a column-0 `models:` is Continue's model list: an indented `  models:` under `context:` is a different
    key and is left alone. `models: []` and `models: # comment` are that same key and are filled in place, so
    the file never ends up with two top-level `models:` keys.
    """
    if not existing_text.strip():
        return "name: B-Line Local\nversion: 1.0.0\nschema: v1\nmodels:\n" + continue_block(cfg, "  ")
    lines = existing_text.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == BEGIN:
            for j in range(i + 1, len(lines)):
                if lines[j].strip() == END:
                    # A re-run must be byte-identical: reuse the indentation this block already has.
                    indent = None
                    for inner in lines[i + 1:j]:
                        m = re.match(r"^(\s*)-(?:\s|$)", inner)
                        if m:
                            indent = m.group(1)
                            break
                    if indent is None:
                        indent = _detect_list_indent(lines, j + 1)
                    return "\n".join(lines[:i] + continue_block(cfg, indent).splitlines()
                                     + lines[j + 1:]) + "\n"
            raise Refused("config.yaml has a bline-connect begin marker with no end marker; fix it by hand first")
    for i, line in enumerate(lines):
        m_empty = re.match(r"^models\s*:\s*\[\s*\](?:\s*(#.*))?$", line)
        if m_empty:
            head = "models:" + (" " + m_empty.group(1) if m_empty.group(1) else "")
            return "\n".join(lines[:i] + [head] + continue_block(cfg, "  ").splitlines()
                             + lines[i + 1:]) + "\n"
        if re.match(r"^models\s*:(?:\s*(?:#.*)?)?$", line):
            indent = _detect_list_indent(lines, i + 1)
            return "\n".join(lines[:i + 1] + continue_block(cfg, indent).splitlines() + lines[i + 1:]) + "\n"
    return existing_text.rstrip("\n") + "\n\nmodels:\n" + continue_block(cfg, "  ")


def continue_launch(cfg):
    return ("# put BLINE_API_KEY in Continue's secret store (the contents of '%s'), or export it in the shell that\n"
            "# starts Continue; then reload Continue:\n%s" % (cfg["keyfile"], _export_cmd(cfg["keyfile"])))


def cline_snippet(cfg):
    return "\n".join([
        "Cline (VS Code / Cursor) - Cline settings panel:",
        "  API Provider : OpenAI Compatible",
        "  Base URL     : %s" % cfg["base_url"],
        "  Model ID     : %s" % cfg["model"],
        "  API Key      : paste the contents of %s (Cline keeps it in VS Code SecretStorage)" % cfg["keyfile"],
        "",
        "Cline stores its key in VS Code SecretStorage, not in a project file: bline-connect never writes a",
        "Cline config. Copy the three values above into the panel, then pick the model in the chat box.",
    ]) + "\n"


def aider_snippet(cfg):
    return "\n".join([
        "Aider - run it with the key read from the key file at launch time:",
        "",
        "OPENAI_API_BASE=\"%s\" \\" % cfg["base_url"],
        "OPENAI_API_KEY=\"%s\" \\" % _key_cmd(cfg["keyfile"]),
        "  aider --model openai/%s" % cfg["model"],
    ]) + "\n"


def openwebui_snippet(cfg):
    return "\n".join([
        "Open WebUI - environment (same host) or the UI settings card:",
        "",
        "export OPENAI_API_BASE_URL=\"%s\"" % cfg["base_url"],
        "export OPENAI_API_KEY=\"%s\"" % _key_cmd(cfg["keyfile"]),
        "",
        "Or in the UI: Admin Panel -> Settings -> Connections -> OpenAI API, URL %s, and paste the contents of" % cfg["base_url"],
        "%s into the key field (Open WebUI stores it; bline-connect never writes it)." % cfg["keyfile"],
        "",
        "In a container 127.0.0.1 is the container itself: use --network host or bind B-Line to a LAN IP.",
    ]) + "\n"


DEFAULT_TARGETS = {
    "codex": "~/.codex/config.toml",
    "opencode": "~/.config/opencode/opencode.json",
    "continue": "~/.continue/config.yaml",
}


def snippet_for(tool, cfg):
    if tool == "codex":
        return codex_block(cfg)
    if tool == "opencode":
        return opencode_merge("", cfg)
    if tool == "continue":
        return continue_merge("", cfg)
    if tool == "cline":
        return cline_snippet(cfg)
    if tool == "aider":
        return aider_snippet(cfg)
    return openwebui_snippet(cfg)


def launch_for(tool, cfg):
    if tool == "codex":
        return codex_launch(cfg)
    if tool == "opencode":
        return opencode_launch(cfg)
    if tool == "continue":
        return continue_launch(cfg)
    if tool == "aider":
        return ('OPENAI_API_BASE="%s" OPENAI_API_KEY="%s" aider --model openai/%s'
                % (cfg["base_url"], _key_cmd(cfg["keyfile"]), cfg["model"]))
    if tool == "openwebui":
        return "export OPENAI_API_BASE_URL=\"%s\"" % cfg["base_url"]
    return "Cline settings panel (no launch command: the key goes in the panel's key field)"


def existing_content(tool, target, cfg):
    """What --write would start from: the file as it is now, merged with the new snippet where that applies."""
    old = _read_file(target)
    if tool == "opencode":
        return opencode_merge(old, cfg)
    if tool == "continue":
        return continue_merge(old, cfg)
    if tool == "codex":
        return replace_block(old, codex_block(cfg))
    return old


def replace_block(existing, block):
    """Replace (or append) the BEGIN..END managed block, leaving every other line of the file alone."""
    lines = existing.splitlines()
    start = end = None
    for i, line in enumerate(lines):
        if line.strip() == BEGIN:
            start = i
        elif line.strip() == END and start is not None and end is None:
            end = i
    if start is not None and end is not None and end > start:
        return "\n".join(lines[:start] + block.splitlines() + lines[end + 1:]).strip("\n") + "\n"
    if start is not None:
        raise Refused("the file has a bline-connect begin marker with no end marker; fix it by hand first")
    body = existing.rstrip("\n")
    if not body:
        return block
    return body + "\n\n" + block


# --- --write: backup, then an atomic replace (never through a symlink) ---

def _mode_of(path):
    try:
        return stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return 0o600


def write_target(target, content):
    """Back up the current file, then replace it atomically. Refuses a symlink target. Returns the backup path."""
    if os.path.islink(target):
        raise Refused("%s is a symlink: bline-connect refuses to write through it (point --target at a real file)"
                      % target)
    parent = os.path.dirname(target) or "."
    if not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    if os.path.isdir(target):
        raise Refused("%s is a directory: bline-connect needs a file" % target)
    backup = ""
    mode = 0o600
    if os.path.exists(target):
        mode = _mode_of(target) or 0o600
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        backup = "%s.bak-%s" % (target, stamp)
        n = 0
        # O_CREAT|O_EXCL|O_NOFOLLOW: never write *through* a symlink already sitting at the backup path (a
        # dangling link included), and create the file 0600 first so no umask window ever exposes it.
        while True:
            try:
                bfd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                break
            except FileExistsError:
                n += 1
                if n > 99:
                    raise Refused("cannot back up %s: %s already exists" % (target, backup))
                backup = "%s.bak-%s.%d" % (target, stamp, n)
        try:
            with os.fdopen(bfd, "wb") as dst:
                with open(target, "rb") as src:
                    while True:
                        chunk = src.read(1 << 20)
                        if not chunk:
                            break
                        dst.write(chunk)
                os.fchmod(dst.fileno(), mode)
        except BaseException:
            try:
                os.unlink(backup)
            except OSError:
                pass
            raise
    fd, tmp = tempfile.mkstemp(prefix=".bline-connect-", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return backup


# --- --check: live /health + authenticated /v1/models against the running B-Line ---

def http_get(url, headers=None, timeout=HTTP_TIMEOUT):
    """(status, body bytes). 0 means the request never got an answer. Never raises.

    Goes through _NO_PROXY_OPENER: no HTTP_PROXY/http_proxy, and a 3xx is reported, never followed.
    """
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except (OSError, http.client.HTTPException):
            body = b""
        try:
            exc.close()
        except Exception:
            pass
        return exc.code, body
    except (OSError, http.client.HTTPException):
        return 0, b""


def http_post(url, body, headers=None, timeout=HTTP_TIMEOUT):
    """(status, body bytes) for a small POST used to prove a route exists. Never raises, no proxy, no redirect."""
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers=dict({"Content-Type": "application/json"}, **(headers or {})))
    try:
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        try:
            rb = exc.read()
        except (OSError, http.client.HTTPException):
            rb = b""
        try:
            exc.close()
        except Exception:
            pass
        return exc.code, rb
    except (OSError, http.client.HTTPException):
        return 0, b""


def read_key(keyfile):
    """The key, in memory only. Never printed, never returned in JSON, never put in a URL."""
    if not os.path.isfile(keyfile):
        raise Refused("the API key file %s does not exist: run scripts/install.sh (bline-connect never prints a key)"
                      % keyfile)
    try:
        with open(keyfile, encoding="utf-8") as fh:
            key = fh.read().strip()
    except OSError as exc:
        raise Refused("cannot read the API key file %s: %s" % (keyfile, exc.strerror or exc))
    if not key:
        raise Refused("the API key file %s is empty: run scripts/install.sh again (bline-connect never prints a key)"
                      % keyfile)
    return key


def _served_ids(body):
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return []
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    ids = []
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("id"), str):
            ids.append(row["id"])
    return ids


def run_check(tool, cfg):
    """Live verification. Returns (ok, checks) where checks is a list of {name, status, detail} dicts."""
    checks = []

    def add(name, ok, detail):
        checks.append({"name": name, "status": "ok" if ok else "fail", "detail": detail})
        return ok

    code, _ = http_get(cfg["base_root"] + "/health")
    ok = add("health", code == 200,
             "GET %s/health -> HTTP %d" % (cfg["base_root"], code) if code else
             "GET %s/health -> no answer (is B-Line running? scripts/bline-ctl.sh start)" % cfg["base_root"])
    if not ok:
        return False, checks
    try:
        key = read_key(cfg["keyfile"])
    except Refused as exc:
        add("key file", False, str(exc))
        return False, checks
    add("key file", True, "read %s (%d bytes, never printed)" % (cfg["keyfile"], len(key)))
    code, body = http_get(cfg["base_url"] + "/models", headers={"Authorization": "Bearer " + key})
    if code != 200:
        add("authenticated /v1/models", False,
            "GET %s/models with Authorization: Bearer <key> -> HTTP %d%s" % (
                cfg["base_url"], code,
                " (the key was rejected)" if code in (401, 403) else ""))
        return False, checks
    ids = _served_ids(body)
    add("authenticated /v1/models", True, "HTTP 200, %d model(s) listed" % len(ids))
    if cfg["model"] in ids:
        add("model %s" % cfg["model"], True, "served by this B-Line")
    else:
        add("model %s" % cfg["model"], False,
            "not in /v1/models; this server serves: %s" % (", ".join(ids) if ids else "(none)"))
        return False, checks
    if tool == "codex":
        # The probe carries the same Bearer header as /v1/models: B-Line's router checks the key BEFORE it routes
        # (bline-router.py rejects every unauthenticated /v1/* path with 401), so an unauthenticated probe cannot
        # tell "route missing" from "key not sent" and would fail on a perfectly healthy install.
        code, _ = http_post(cfg["base_url"] + "/responses", b"{}", headers={"Authorization": "Bearer " + key})
        present = code in (200, 400, 405, 415, 422)
        add("/v1/responses", present,
            "POST %s/responses with Authorization: Bearer <key> and an empty body -> HTTP %d (%s)" % (
                cfg["base_url"], code,
                "route exists" if present else
                ("the key was rejected" if code in (401, 403) else "no such route; Codex CLI needs the Responses API")))
        if not present:
            return False, checks
    return all(c["status"] == "ok" for c in checks), checks


# --- output ---

def emit(text, as_json, payload):
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=False))
    else:
        print(text.rstrip("\n"))


def cmd_list(cfg, as_json):
    rows = []
    for tool in TOOL_ORDER:
        writable = tool in FILE_TOOLS
        rows.append({
            "tool": tool,
            "supports_write": writable,
            "config": DEFAULT_TARGETS[tool] if writable else "(none: UI or environment setup)",
            "what": {
                "codex": "managed block in ~/.codex/config.toml (provider + profile, env_key = \"BLINE_API_KEY\")",
                "opencode": "provider.bline merged into ~/.config/opencode/opencode.json",
                "continue": "model entry in ~/.continue/config.yaml (apiKey: ${{ secrets.BLINE_API_KEY }})",
                "cline": "print the values for Cline's settings panel (key lives in VS Code SecretStorage)",
                "aider": "print the OPENAI_API_BASE / OPENAI_API_KEY launch command",
                "openwebui": "print the Open WebUI env vars and the UI settings card values",
            }[tool],
        })
    if as_json:
        emit("", True, {"command": "list", "base_url": cfg["base_url"], "model": cfg["model"],
                        "keyfile": cfg["keyfile"], "has_layout": cfg["has_layout"], "notes": cfg["notes"],
                        "tools": rows})
        return 0
    lines = ["B-Line connect targets (base URL %s, model %s, key file %s)" % (cfg["base_url"], cfg["model"], cfg["keyfile"])]
    for note in cfg["notes"]:
        lines.append("note: %s" % note)
    lines.append("")
    lines.append("%-10s %-9s %s" % ("TOOL", "--WRITE", "WHAT IT DOES"))
    for row in rows:
        lines.append("%-10s %-9s %s" % (row["tool"], "yes" if row["supports_write"] else "no", row["what"]))
    lines.append("")
    lines.append("The raw API key is never printed and never written into a config file; --write backs up an")
    lines.append("existing file first and replaces it atomically. See docs/connect.md.")
    emit("\n".join(lines), False, None)
    return 0


def cmd_snippet(tool, cfg, action, target, as_json):
    snippet = snippet_for(tool, cfg)
    payload = {
        "command": "connect",
        "tool": tool,
        "action": action,
        "base_url": cfg["base_url"],
        "model": cfg["model"],
        "keyfile": cfg["keyfile"],
        "has_layout": cfg["has_layout"],
        "notes": cfg["notes"],
        "target": target,
        "writes_config": tool in FILE_TOOLS,
        "launch": launch_for(tool, cfg),
        "snippet": snippet,
        "files_changed": [],
    }
    if as_json:
        emit("", True, payload)
        return 0
    head = ["tool:     %s" % tool,
            "action:   %s%s" % (action, " (no files changed)" if action == "dry-run" else ""),
            "base URL: %s   (from %s)" % (cfg["base_url"], "layout" if cfg["has_layout"] else "defaults"),
            "model ID: %s   (%s)" % (cfg["model"], cfg["model_source"]),
            "key file: %s   (contents never printed, never written into a config)" % cfg["keyfile"]]
    for note in cfg["notes"]:
        head.append("note:     %s" % note)
    if target:
        state = "exists" if os.path.exists(target) else "would be created"
        head.append("target:   %s   (%s)" % (target, state))
    lines = ["\n".join(head), "", "--- snippet ---", snippet.rstrip("\n"), "", "--- launch ---", launch_for(tool, cfg)]
    emit("\n".join(lines), False, None)
    return 0


def cmd_write(tool, cfg, target, as_json):
    if tool not in FILE_TOOLS:
        msg = "%s uses UI/env setup, nothing to write; run without --write to view snippet" % tool
        if as_json:
            emit("", True, {"command": "connect", "tool": tool, "action": "write", "ok": False, "error": msg,
                            "files_changed": []})
            return 2
        emit(msg, False, None)
        return 2
    target = os.path.abspath(os.path.expanduser(target))
    # Refuse a symlink or a directory BEFORE reading anything: existing_content() would otherwise read straight
    # through the link (write_target() keeps its own check as defense in depth).
    if os.path.islink(target):
        raise Refused("%s is a symlink: bline-connect refuses to write through it (point --target at a real file)"
                      % target)
    if os.path.isdir(target):
        raise Refused("%s is a directory: bline-connect needs a file" % target)
    content = existing_content(tool, target, cfg)
    backup = write_target(target, content)
    payload = {"command": "connect", "tool": tool, "action": "write", "ok": True, "target": target,
               "backup": backup or None, "base_url": cfg["base_url"], "model": cfg["model"],
               "keyfile": cfg["keyfile"], "files_changed": [target] + ([backup] if backup else []),
               "notes": cfg["notes"]}
    if as_json:
        emit("", True, payload)
        return 0
    lines = ["wrote %s" % target,
             "  base URL %s, model %s" % (cfg["base_url"], cfg["model"]),
             "  the key is referenced by name only (BLINE_API_KEY); the raw key is in %s and was not written"
             % cfg["keyfile"]]
    lines.append("  backup: %s" % (backup if backup else "(new file, nothing to back up)"))
    lines.append("")
    lines.append("--- launch ---")
    lines.append(launch_for(tool, cfg))
    emit("\n".join(lines), False, None)
    return 0


def cmd_check(tool, cfg, as_json):
    try:
        ok, checks = run_check(tool, cfg)
    except Refused as exc:
        if as_json:
            emit("", True, {"command": "connect", "tool": tool, "action": "check", "ok": False, "error": str(exc),
                            "base_url": cfg["base_url"], "model": cfg["model"], "keyfile": cfg["keyfile"]})
            return 1
        emit("check failed: %s" % exc, False, None)
        return 1
    payload = {"command": "connect", "tool": tool, "action": "check", "ok": ok, "base_url": cfg["base_url"],
               "model": cfg["model"], "keyfile": cfg["keyfile"], "notes": cfg["notes"], "checks": checks}
    if as_json:
        emit("", True, payload)
        return 0 if ok else 1
    lines = ["check %s against %s" % (tool, cfg["base_url"])]
    for c in checks:
        lines.append("  %-4s %-24s %s" % ("ok" if c["status"] == "ok" else "FAIL", c["name"], c["detail"]))
    lines.append("")
    lines.append("healthy and authenticated" if ok else "not ready: fix the lines above (the API key was never printed)")
    emit("\n".join(lines), False, None)
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="bline-ctl.sh connect",
        description="Connect your coding tools to this B-Line install (never prints or writes the raw API key).",
        epilog="tools: list, %s" % ", ".join(TOOL_ORDER))
    ap.add_argument("tool", nargs="?", default="list", help="list, codex, opencode, continue, cline, aider, openwebui")
    ap.add_argument("--dry-run", action="store_true", help="print the snippet and launch command, change nothing (default)")
    ap.add_argument("--write", action="store_true", help="write the config file (codex, opencode, continue only)")
    ap.add_argument("--check", action="store_true", help="live /health + authenticated /v1/models check")
    ap.add_argument("--target", help="config file to read/write instead of the tool's default path")
    ap.add_argument("--bline-home", default=os.environ.get("BLINE_HOME") or os.path.expanduser("~/.local/share/bline"),
                    help="B-Line home holding layout and api-key (default %(default)s)")
    ap.add_argument("--json", action="store_true", help="machine-readable output (never contains the API key)")
    args = ap.parse_args(argv)

    chosen = [n for n, on in (("--dry-run", args.dry_run), ("--write", args.write), ("--check", args.check)) if on]
    if len(chosen) > 1:
        emit("bline-connect: use only one of %s" % " or ".join(chosen), False, None)
        return 2
    tool = args.tool
    if tool not in TOOL_ORDER and tool != "list":
        emit("bline-connect: unknown tool '%s'; supported: list, %s" % (tool, ", ".join(TOOL_ORDER)), False, None)
        return 2
    if args.target and tool not in FILE_TOOLS:
        emit("bline-connect: --target applies only to the file-backed tools (%s)" % ", ".join(FILE_TOOLS), False, None)
        return 2
    cfg = resolve(os.path.abspath(os.path.expanduser(args.bline_home)))
    target = os.path.abspath(os.path.expanduser(args.target)) if args.target else (
        os.path.abspath(os.path.expanduser(DEFAULT_TARGETS[tool])) if tool in FILE_TOOLS else "")
    if tool == "list":
        return cmd_list(cfg, args.json)
    if args.check:
        return cmd_check(tool, cfg, args.json)
    if args.write:
        return cmd_write(tool, cfg, target, args.json)
    return cmd_snippet(tool, cfg, "dry-run", target, args.json)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Refused as exc:
        print("bline-connect: %s" % exc, file=sys.stderr)
        sys.exit(2)
    except OSError as exc:
        print("bline-connect: %s" % (exc.strerror or exc), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
