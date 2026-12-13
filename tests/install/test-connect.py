#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
# F18 regression tests for scripts/bline-connect.py and `scripts/bline-ctl.sh connect`.
# Host only: stdlib only, one loopback fake B-Line server on an ephemeral port, no GPU, no external network, no
# sudo, no writes outside one mktemp folder (removed on exit). Every run gets HOME=<temp> so a test can never touch
# the real ~/.codex, ~/.config/opencode or ~/.continue. The API key sentinel below must never appear in any output.
#   PYTHONDONTWRITEBYTECODE=1 python3 -I -B tests/install/test-connect.py
import importlib.util
import glob
import http.server
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
CONNECT = os.path.join(REPO, "scripts", "bline-connect.py")
CTL = os.path.join(REPO, "scripts", "bline-ctl.sh")
SENTINEL = "bline-SECRET-SENTINEL-999999999999"
PASS = FAIL = 0
WORK = tempfile.mkdtemp(prefix="f18-test-connect-")
FAILURES = []


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS  %s" % name)
    else:
        FAIL += 1
        FAILURES.append(name)
        print("FAIL  %s%s" % (name, ("\n      " + str(detail).strip().replace("\n", "\n      ")) if detail else ""))


def run(args, home, extra_env=None, timeout=60):
    """Run one command with HOME and BLINE_HOME inside the temp folder; returns (rc, stdout, stderr).

    A value of None in extra_env UNSETS that variable, so a test can prove a proxy is really absent."""
    env = dict(os.environ)
    env.update({"HOME": home, "BLINE_HOME": home, "PYTHONDONTWRITEBYTECODE": "1", "LC_ALL": "C"})
    env.pop("BLINE_API_KEY", None)
    if extra_env:
        for key, val in extra_env.items():
            if val is None:
                env.pop(key, None)
            else:
                env[key] = val
    proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env, cwd=REPO)
    return proc.returncode, proc.stdout, proc.stderr


def connect(args, home, **kw):
    return run([sys.executable, "-I", CONNECT] + list(args), home, **kw)


def ctl(args, home, **kw):
    return run([CTL, "connect"] + list(args), home, **kw)


def mkhome(name, layout=None, key=SENTINEL, keymode=0o600):
    """A B-Line home: <work>/<name> with an optional layout and an api-key holding the sentinel."""
    home = os.path.join(WORK, name)
    os.makedirs(home, exist_ok=True)
    if layout is not None:
        with open(os.path.join(home, "layout"), "w", encoding="utf-8") as fh:
            fh.write(layout.replace("@REPO@", REPO))
    if key is not None:
        path = os.path.join(home, "api-key")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(key)
        os.chmod(path, keymode)
    return home


def target_of(home, rel):
    path = os.path.join(home, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def snapshot(folder):
    """{relative path: (size, mtime_ns, sha of content)} for every file under folder, for zero-change proofs."""
    out = {}
    for root, _dirs, files in os.walk(folder):
        for name in files:
            path = os.path.join(root, name)
            rel = os.path.relpath(path, folder)
            with open(path, "rb") as fh:
                data = fh.read()
            out[rel] = (len(data), os.stat(path).st_mtime_ns, hash(data))
    return out


def files_under(folder):
    out = {}
    for root, _dirs, files in os.walk(folder):
        for name in files:
            path = os.path.join(root, name)
            with open(path, "rb") as fh:
                out[os.path.relpath(path, folder)] = fh.read().decode("utf-8", "replace")
    return out


def closed_port():
    """A port nothing is listening on (bound, then released immediately)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class FakeBLine(http.server.BaseHTTPRequestHandler):
    """A tiny stand-in for the B-Line front door: /health, authenticated /v1/models, and a /v1/responses route.

    Like scripts/bline-router.py it checks the API key BEFORE it routes (bline-router.py rejects every
    unauthenticated /v1/* path with 401), so a probe that forgets the Authorization header gets 401 here too.
    """
    served = "qwen4-35b-a3b"
    key = SENTINEL
    health_code = 200
    auths = []
    posts = []
    post_auths = []

    def log_message(self, *_args):
        pass

    def _send(self, code, body=b""):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            return self._send(FakeBLine.health_code, b'{"status":"ok"}')
        if path == "/v1/models":
            auth = self.headers.get("Authorization", "")
            FakeBLine.auths.append(auth)
            if auth != "Bearer " + FakeBLine.key:
                return self._send(401, b'{"error":{"message":"invalid api key"}}')
            body = json.dumps({"object": "list", "data": [{"id": FakeBLine.served, "object": "model"}]}).encode()
            return self._send(200, body)
        return self._send(404, b'{"error":{"message":"no such route"}}')

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        path = self.path.split("?")[0]
        FakeBLine.posts.append(path)
        auth = self.headers.get("Authorization", "")
        FakeBLine.post_auths.append((path, auth))
        if path.startswith("/v1/") and auth != "Bearer " + FakeBLine.key:
            return self._send(401, b'{"error":{"message":"invalid or missing API key"}}')
        if path == "/v1/responses":
            return self._send(400, b'{"error":{"message":"empty request"}}')
        return self._send(404, b'{"error":{"message":"no such route"}}')


def start_server():
    FakeBLine.auths = []
    FakeBLine.posts = []
    FakeBLine.post_auths = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeBLine)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, srv.server_address[1]


def load_module(name, path):
    """Import a scripts/*.py file (dashes in the name) as a module so tests can call its functions directly."""
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TrapProxy(http.server.BaseHTTPRequestHandler):
    """A stand-in HTTP proxy: it records every request line and Authorization header it is handed, then 502s.

    A correct bline-connect never talks to it at all, so an empty hit list is the proof that HTTP_PROXY was
    ignored and that no Bearer header left the process.
    """
    hits = []

    def log_message(self, *_args):
        pass

    def _record(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        TrapProxy.hits.append((self.command, self.path, self.headers.get("Authorization", "")))
        body = b'{"error":"trap proxy"}'
        self.send_response(502)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _record
    do_POST = _record
    do_CONNECT = _record


class RedirectBLine(http.server.BaseHTTPRequestHandler):
    """/health 200, every other route 302 Found -> Location: the trap proxy's /steal.

    Following that redirect would carry the Authorization header to a server that is not B-Line."""
    location = ""

    def log_message(self, *_args):
        pass

    def _send(self, code, body=b"", headers=None):
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            return self._send(200, b'{"status":"ok"}')
        # every other route (including /v1/models and /v1/responses) is a redirect to the trap
        return self._send(302, b"", {"Location": RedirectBLine.location})

    do_POST = do_GET


def start_trap():
    TrapProxy.hits = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TrapProxy)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def start_redirect(location):
    RedirectBLine.location = location
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectBLine)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


TOOLS = ("codex", "opencode", "continue", "cline", "aider", "openwebui")
FILE_TOOLS = ("codex", "opencode", "continue")
DEFAULT_TARGET = {"codex": ".codex/config.toml", "opencode": ".config/opencode/opencode.json",
                  "continue": ".continue/config.yaml"}

try:
    # ---------------------------------------------------------------- 1. help, list, ctl wiring
    check("bline-connect.py is executable (0755)", os.access(CONNECT, os.X_OK), oct(os.stat(CONNECT).st_mode))
    check("tests/install/test-connect.py is executable (0755)", os.access(os.path.abspath(__file__), os.X_OK))

    bare = mkhome("bare", layout=None)
    rc, out, err = connect(["--help"], bare)
    check("connect --help exits 0 and names every tool",
          rc == 0 and all(t in out for t in TOOLS), (rc, out, err))
    rc, out, err = run([CTL, "--help"], bare)
    check("bline-ctl.sh usage lists connect", rc == 0 and "connect [TOOL]" in out, (rc, out))

    rc, out, err = ctl(["list"], bare)
    check("ctl connect list works with no layout (rc 0)", rc == 0, (rc, out, err))
    check("no-layout list names all six tools and the default key file",
          all(t in out for t in TOOLS) and os.path.join(bare, "api-key") in out, out)
    check("no-layout list says the layout is missing (plain note)", "no layout" in out or "no %s" % bare in out, out)
    check("no-layout list falls back to http://127.0.0.1:8000/v1 and qwen4-35b-a3b",
          "http://127.0.0.1:8000/v1" in out and "qwen4-35b-a3b" in out, out)
    rc, out_json, err = connect(["list", "--json"], bare)
    emptylay = mkhome("emptylay", "")
    rc_e, out_e, err_e = connect(["list", "--json"], emptylay)
    check("an empty layout file counts as no layout (clean defaults + the plain note)",
          rc_e == 0 and json.loads(out_e)["has_layout"] is False
          and json.loads(out_e)["base_url"] == "http://127.0.0.1:8000/v1" and json.loads(out_e)["notes"],
          (rc_e, out_e[:300], err_e[:300]))
    payload = json.loads(out_json) if rc == 0 else {}
    check("connect list --json is valid JSON and marks --write support per tool",
          rc == 0 and [r["tool"] for r in payload.get("tools", [])] == list(TOOLS)
          and [r["supports_write"] for r in payload.get("tools", [])] == [True, True, True, False, False, False],
          (rc, out_json[:400], err))
    check("connect list --json never contains the sentinel", SENTINEL not in out_json, out_json[:400])

    rc, out, err = ctl(["nope"], bare)
    check("an unknown tool exits 2 with a plain message", rc == 2 and "unknown tool" in (out + err), (rc, out, err))
    rc, out, err = connect(["codex", "--dry-run", "--write"], bare)
    check("two modes at once (--dry-run --write) exit 2", rc == 2, (rc, out, err))
    rc, out, err = connect(["cline", "--target", "/tmp/x"], bare)
    check("--target on a UI tool exits 2 (only file-backed tools take --target)",
          rc == 2 and "--target" in (out + err), (rc, out, err))

    # ------------------------------------------- 2. snippets for every tool, from three layout shapes
    single = mkhome("single", "repo=@REPO@\nhost=0.0.0.0\nport=8123\nmodel_kind=qwen38\n")
    routed = mkhome("routed", "repo=@REPO@\nhost=localhost\nrouter 9100\ncopy copy1 0 8200 135\n")
    wild = mkhome("wild", "host=\ncopy c 0 8300 -\nserved_name=my-own-name\n")
    expect = {
        single: ("http://127.0.0.1:8123/v1", "qwen38-flash-next-w4a16-intel"),
        routed: ("http://127.0.0.1:9100/v1", "qwen4-35b-a3b"),
        wild: ("http://127.0.0.1:8300/v1", "my-own-name"),
    }
    for home, (base_url, model) in expect.items():
        for tool in TOOLS:
            rc, out, err = connect([tool, "--dry-run", "--json"], home)
            data = json.loads(out) if rc == 0 else {}
            check("dry-run %s @ %s: rc 0, base URL %s, model %s" % (tool, os.path.basename(home), base_url, model),
                  rc == 0 and data.get("base_url") == base_url and data.get("model") == model,
                  (rc, out[:300], err[:300]))
            check("dry-run %s @ %s never leaks the key" % (tool, os.path.basename(home)),
                  SENTINEL not in out + err, (out[:200], err[:200]))
        rc, out, err = connect(["list", "--json"], home)
        check("list @ %s reports the layout's base URL" % os.path.basename(home),
              rc == 0 and json.loads(out)["base_url"] == base_url, (rc, out[:200]))
        check("list @ %s reports keyfile inside that B-Line home" % os.path.basename(home),
              rc == 0 and json.loads(out)["keyfile"] == os.path.join(home, "api-key"), out[:200])

    home = single
    rc, out, err = connect(["codex", "--dry-run"], home)
    check("codex snippet has the provider, profile, env_key and responses wire API",
          rc == 0 and all(s in out for s in ('[model_providers.bline]', 'env_key = "BLINE_API_KEY"',
                                             'wire_api = "responses"', '[profiles.bline]',
                                             'base_url = "http://127.0.0.1:8123/v1"',
                                             'model = "qwen38-flash-next-w4a16-intel"',
                                             "# --- bline-connect begin ---", "# --- bline-connect end ---")),
          (rc, out))
    key_cmd = "$(cat %s)" % shlex.quote(os.path.join(home, "api-key"))
    check("codex launch line reads the key file at launch time (shell-quoted path, key never inline)",
          """BLINE_API_KEY="%s" codex --profile bline""" % key_cmd in out, out)
    rc, out, err = connect(["opencode", "--dry-run", "--json"], home)
    data = json.loads(out) if rc == 0 else {}
    snippet = json.loads(data.get("snippet") or "{}")
    bline = snippet["provider"]["bline"]
    check("opencode snippet uses the {env:BLINE_API_KEY} placeholder and the openai-compatible npm package",
          bline["options"]["apiKey"] == "{env:BLINE_API_KEY}"
          and bline["npm"] == "@ai-sdk/openai-compatible"
          and bline["options"]["baseURL"] == "http://127.0.0.1:8123/v1"
          and list(bline["models"]) == ["qwen38-flash-next-w4a16-intel"], snippet)
    rc, out, err = connect(["continue", "--dry-run"], home)
    check("continue snippet uses ${{ secrets.BLINE_API_KEY }} and the apiBase",
          "${{ secrets.BLINE_API_KEY }}" in out and "apiBase: http://127.0.0.1:8123/v1" in out, out)
    rc, out, err = connect(["cline", "--dry-run"], home)
    check("cline snippet gives panel values and the SecretStorage note",
          rc == 0 and "OpenAI Compatible" in out and "SecretStorage" in out
          and "http://127.0.0.1:8123/v1" in out and "qwen38-flash-next-w4a16-intel" in out, out)
    rc, out, err = connect(["aider", "--dry-run"], home)
    check("aider snippet is an env launch command that reads the key file",
          'OPENAI_API_BASE="http://127.0.0.1:8123/v1"' in out
          and """OPENAI_API_KEY="%s\"""" % key_cmd in out
          and "aider --model openai/qwen38-flash-next-w4a16-intel" in out, out)
    rc, out, err = connect(["openwebui", "--dry-run"], home)
    check("openwebui snippet sets OPENAI_API_BASE_URL and points at the UI card",
          'export OPENAI_API_BASE_URL="http://127.0.0.1:8123/v1"' in out
          and "Admin Panel -> Settings -> Connections -> OpenAI API" in out, out)
    odd = mkhome("odd home's", "repo=@REPO@\nhost=127.0.0.1\nport=8123\n")
    rc, out, err = connect(["aider", "--dry-run"], odd)
    quoted = shlex.quote(os.path.join(odd, "api-key"))
    check("a keyfile path with a quote or a space is shell-quoted in the printed launch command",
          rc == 0 and quoted != os.path.join(odd, "api-key") and """OPENAI_API_KEY="$(cat %s)\"""" % quoted in out,
          (quoted, out))
    rc, out, err = connect(["openwebui", "--write"], home)
    check("openwebui --write exits 2 with the plain 'nothing to write' message",
          rc == 2 and "uses UI/env setup, nothing to write" in (out + err), (rc, out, err))
    rc, out, err = connect(["cline", "--write"], home)
    check("cline --write exits 2 with the plain 'nothing to write' message",
          rc == 2 and "uses UI/env setup, nothing to write" in (out + err), (rc, out, err))
    rc, out, err = connect(["aider", "--write"], home)
    check("aider --write exits 2 with the plain 'nothing to write' message",
          rc == 2 and "uses UI/env setup, nothing to write" in (out + err), (rc, out, err))

    # ------------------------------------------------------ 3. the sentinel never appears anywhere
    srv, port = start_server()
    FakeBLine.served = "qwen4-35b-a3b"
    FakeBLine.key = SENTINEL
    # the layout points at the live fake server, so these --check runs really read the key file and authenticate
    leak_home = mkhome("leak", "repo=@REPO@\nhost=127.0.0.1\nport=%d\n" % port)
    try:
        for tool in TOOLS:
            for extra in ([], ["--json"]):
                rc, out, err = connect([tool, "--dry-run"] + extra, leak_home)
                check("sentinel absent from %s --dry-run %s" % (tool, " ".join(extra) or "plain"),
                      SENTINEL not in out + err, (out[:300], err[:300]))
                rc, out, err = connect([tool, "--write", "--target", target_of(leak_home, "w/%s.cfg" % tool)] + extra,
                                       leak_home)
                check("sentinel absent from %s --write %s output" % (tool, " ".join(extra) or "plain"),
                      SENTINEL not in out + err, (out[:300], err[:300]))
            rc, out, err = connect([tool, "--check"], leak_home)
            check("sentinel absent from %s --check output" % tool, SENTINEL not in out + err, (out[:300], err[:300]))
            rc, out, err = connect([tool, "--check", "--json"], leak_home)
            check("sentinel absent from %s --check --json output" % tool, SENTINEL not in out + err, (out[:300], err[:300]))
        dead = mkhome("dead", "repo=@REPO@\nhost=127.0.0.1\nport=%d\n" % closed_port())
        for tool in TOOLS:
            rc, out, err = connect([tool, "--check"], dead)
            check("sentinel absent from %s --check against a dead port" % tool,
                  rc != 0 and SENTINEL not in out + err, (rc, out[:300], err[:300]))
        nokey = mkhome("nokey", "repo=@REPO@\nhost=127.0.0.1\nport=%d\n" % port, key=None)
        rc, out, err = connect(["codex", "--check"], nokey)
        check("--check with a missing key file fails cleanly and never prints a key",
              rc != 0 and "key file" in (out + err) and SENTINEL not in out + err, (rc, out, err))
        emptykey = mkhome("emptykey", "repo=@REPO@\nhost=127.0.0.1\nport=%d\n" % port, key="")
        rc, out, err = connect(["codex", "--check"], emptykey)
        check("--check with an empty key file fails cleanly", rc != 0 and "empty" in (out + err), (rc, out, err))
        written = files_under(leak_home)
        bad = sorted(p for p, text in written.items() if SENTINEL in text and not p.endswith("api-key"))
        check("no generated config under the B-Line home holds the sentinel", not bad, bad)
    finally:
        srv.shutdown()
        srv.server_close()

    # ------------------------------------------------------------- 4. --dry-run changes nothing
    dry = mkhome("dry", "repo=@REPO@\nhost=0.0.0.0\nport=8123\n")
    dry_target = target_of(dry, "codex/config.toml")
    with open(dry_target, "w", encoding="utf-8") as fh:
        fh.write("[model_providers.user]\nname = \"mine\"\n")
    before = snapshot(dry)
    for tool in TOOLS:
        args = [tool, "--dry-run"]
        if tool in FILE_TOOLS:
            args += ["--target", dry_target]
        rc, out, err = connect(args, dry)
        check("dry-run %s exits 0" % tool, rc == 0, (rc, out, err))
    after = snapshot(dry)
    check("--dry-run modified zero files in the B-Line home (contents, sizes and mtimes identical)",
          before == after, {"before": sorted(before), "after": sorted(after)})
    check("--dry-run left the default target unwritten", not os.path.exists(os.path.join(dry, ".codex")))

    # --------------------------------------------------------------------- 5. --write behaviour
    wh = mkhome("write", "repo=@REPO@\nhost=127.0.0.1\nport=8123\n")
    codex_t = os.path.join(wh, "fresh", "deep", "config.toml")
    check("the --write target's parent folders do not exist before the write", not os.path.exists(os.path.dirname(codex_t)))
    rc, out, err = connect(["codex", "--write", "--target", codex_t], wh)
    made = open(codex_t, encoding="utf-8").read() if os.path.exists(codex_t) else ""
    check("codex --write creates the file and the managed block", rc == 0 and "[model_providers.bline]" in made
          and "[profiles.bline]" in made and "# --- bline-connect end ---" in made, (rc, out, err))
    check("codex --write creates the missing parent folders itself",
          os.path.isfile(codex_t) and os.path.isdir(os.path.dirname(codex_t)), codex_t)
    check("codex --write writes mode 0600", oct(os.stat(codex_t).st_mode & 0o777) == "0o600",
          oct(os.stat(codex_t).st_mode))
    check("codex --write output names the target and says the key was not written",
          codex_t in out and "not written" in out, out)
    first = made
    rc, out, err = connect(["codex", "--write", "--target", codex_t], wh)
    second = open(codex_t, encoding="utf-8").read()
    check("codex --write is idempotent (second run leaves the file byte-identical)", first == second,
          (first, second))
    check("codex --write never duplicates the bline provider block",
          second.count("[model_providers.bline]") == 1 and second.count("# --- bline-connect begin ---") == 1,
          second)
    user_t = target_of(wh, "codex-user/config.toml")
    with open(user_t, "w", encoding="utf-8") as fh:
        fh.write("[model_providers.other]\nname = \"theirs\"\nbase_url = \"http://example.invalid/v1\"\n\n"
                 "[profiles.theirs]\nmodel = \"theirs\"\n")
    rc, out, err = connect(["codex", "--write", "--target", user_t], wh)
    merged = open(user_t, encoding="utf-8").read()
    check("codex --write keeps the user's other providers and profiles",
          rc == 0 and "[model_providers.other]" in merged and "[profiles.theirs]" in merged
          and "http://example.invalid/v1" in merged and "[model_providers.bline]" in merged, merged)
    backups = sorted(glob.glob(user_t + ".bak-*"))
    check("codex --write made exactly one timestamped .bak- backup of the pre-existing file",
          len(backups) == 1 and open(backups[0], encoding="utf-8").read().startswith("[model_providers.other]"),
          (backups, merged[:80]))
    check("the backup name ends in a UTC timestamp (YYYYMMDDTHHMMSSZ)",
          bool(backups) and re.search(r"\.bak-\d{8}T\d{6}Z(\.\d+)?$", os.path.basename(backups[0])) is not None,
          [os.path.basename(b) for b in backups])
    loose_t = target_of(wh, "codex-loose/config.toml")
    with open(loose_t, "w", encoding="utf-8") as fh:
        fh.write("[model_providers.other]\nname = \"theirs\"\n")
    os.chmod(loose_t, 0o644)
    rc, out, err = connect(["codex", "--write", "--target", loose_t], wh)
    check("rewriting an existing file keeps that file's own mode (0644 stays 0644, backup too)",
          rc == 0 and oct(os.stat(loose_t).st_mode & 0o777) == "0o644"
          and oct(os.stat(glob.glob(loose_t + ".bak-*")[0]).st_mode & 0o777) == "0o644",
          (oct(os.stat(loose_t).st_mode), glob.glob(loose_t + ".bak-*")))

    oc_t = target_of(wh, "opencode/opencode.json")
    with open(oc_t, "w", encoding="utf-8") as fh:
        json.dump({"$schema": "https://opencode.ai/config.json", "theme": "dark",
                   "provider": {"anthropic": {"npm": "@ai-sdk/anthropic"}, "openai": {"npm": "@ai-sdk/openai"}},
                   "model": "anthropic/claude"}, fh)
    oc_before = open(oc_t, encoding="utf-8").read()
    rc, out, err = connect(["opencode", "--write", "--target", oc_t], wh)
    oc_after = json.loads(open(oc_t, encoding="utf-8").read()) if rc == 0 else {}
    check("opencode --write merges provider.bline and keeps every other provider and top-level key",
          rc == 0 and set(oc_after.get("provider", {})) == {"anthropic", "openai", "bline"}
          and oc_after.get("theme") == "dark" and oc_after.get("$schema") == "https://opencode.ai/config.json"
          and oc_after.get("model") == "anthropic/claude", oc_after)
    check("opencode --write left the user's model choice alone and wrote a placeholder apiKey",
          oc_after.get("provider", {}).get("bline", {}).get("options", {}).get("apiKey") == "{env:BLINE_API_KEY}",
          oc_after)
    check("opencode --write backed up the pre-existing JSON",
          len(glob.glob(oc_t + ".bak-*")) == 1 and json.loads(open(glob.glob(oc_t + ".bak-*")[0],
                                                                   encoding="utf-8").read())["theme"] == "dark",
          glob.glob(oc_t + ".bak-*"))
    corrupt_t = target_of(wh, "opencode-bad/opencode.json")
    with open(corrupt_t, "w", encoding="utf-8") as fh:
        fh.write("{ this is not json ")
    rc, out, err = connect(["opencode", "--write", "--target", corrupt_t], wh)
    check("opencode --write refuses a corrupt opencode.json (rc 2, file untouched, no backup)",
          rc == 2 and open(corrupt_t, encoding="utf-8").read() == "{ this is not json "
          and not glob.glob(corrupt_t + ".bak-*") and "refuses" in (out + err), (rc, out, err))
    # Regression (c643 audit F18 #1): an existing opencode.json with NO "provider" key used to crash with
    # TypeError: 'NoneType' object is not iterable on dict(prov) when prov was None.
    for label, seed in (("theme-only", '{"theme": "dark"}\n'), ("empty-object", "{}\n")):
        nop_t = target_of(wh, "opencode-noprovider-%s/opencode.json" % label)
        with open(nop_t, "w", encoding="utf-8") as fh:
            fh.write(seed)
        rc, out, err = connect(["opencode", "--write", "--target", nop_t], wh)
        nop_after = json.loads(open(nop_t, encoding="utf-8").read()) if rc == 0 else {}
        nop_baks = glob.glob(nop_t + ".bak-*")
        check("opencode --write on an existing %s opencode.json with no \"provider\" key succeeds (rc 0, no TypeError)"
              % label,
              rc == 0 and "Traceback" not in err and "TypeError" not in (out + err), (rc, out, err))
        check("opencode --write on a \"provider\"-less opencode.json keeps every key the user already had",
              (nop_after.get("theme") == "dark" and set(nop_after) == {"theme", "provider", "model"})
              if label == "theme-only" else set(nop_after) == {"provider", "model"}, nop_after)
        check("opencode --write on a \"provider\"-less opencode.json adds exactly the bline provider and the bline model",
              set(nop_after.get("provider", {})) == {"bline"}
              and nop_after.get("model") == "bline/qwen4-35b-a3b"
              and nop_after.get("provider", {}).get("bline", {}).get("options", {}).get("baseURL")
              == "http://127.0.0.1:8123/v1", nop_after)
        check("opencode --write on a \"provider\"-less opencode.json still backs up the pre-existing file",
              len(nop_baks) == 1 and open(nop_baks[0], encoding="utf-8").read() == seed, nop_baks)
    cont_t = target_of(wh, "continue/config.yaml")
    rc, out, err = connect(["continue", "--write", "--target", cont_t], wh)
    fresh_yaml = open(cont_t, encoding="utf-8").read() if rc == 0 else ""
    check("continue --write creates a valid-looking config.yaml with the model entry",
          rc == 0 and fresh_yaml.startswith("name: B-Line Local") and "\nmodels:\n" in fresh_yaml
          and "apiKey: ${{ secrets.BLINE_API_KEY }}" in fresh_yaml, (rc, out, err, fresh_yaml))
    rc, out, err = connect(["continue", "--write", "--target", cont_t], wh)
    check("continue --write is idempotent (one managed block, byte-identical second run)",
          open(cont_t, encoding="utf-8").read() == fresh_yaml
          and open(cont_t, encoding="utf-8").read().count("# --- bline-connect begin ---") == 1,
          open(cont_t, encoding="utf-8").read())
    cont2 = target_of(wh, "continue-user/config.yaml")
    with open(cont2, "w", encoding="utf-8") as fh:
        fh.write("name: My Continue\nversion: 1.0.0\nschema: v1\nmodels:\n"
                 "  - name: Theirs\n    provider: openai\n    model: theirs\n")
    rc, out, err = connect(["continue", "--write", "--target", cont2], wh)
    kept = open(cont2, encoding="utf-8").read()
    check("continue --write inserts under models: and keeps the user's own model and header",
          rc == 0 and "name: My Continue" in kept and "name: Theirs" in kept and "model: theirs" in kept
          and "bline-connect begin" in kept, kept)
    check("continue --write backed up the pre-existing file", len(glob.glob(cont2 + ".bak-*")) == 1,
          glob.glob(cont2 + ".bak-*"))

    real_t = target_of(wh, "sym/real.toml")
    with open(real_t, "w", encoding="utf-8") as fh:
        fh.write("[model_providers.keep]\nname = \"keep\"\n")
    link_t = os.path.join(wh, "sym", "link.toml")
    os.symlink(real_t, link_t)
    rc, out, err = connect(["codex", "--write", "--target", link_t], wh)
    check("codex --write refuses a symlink target (rc 2) and leaves the real file alone",
          rc == 2 and "symlink" in (out + err) and open(real_t, encoding="utf-8").read() == "[model_providers.keep]\nname = \"keep\"\n",
          (rc, out, err))
    rc, out, err = connect(["codex", "--write", "--target", os.path.join(wh, "sym")], wh)
    check("codex --write refuses a directory target", rc == 2 and "directory" in (out + err), (rc, out, err))
    # Regression (c643 audit F18 #2): cmd_write() must refuse a symlink/directory BEFORE existing_content() reads
    # through the link, so a link to a non-JSON file gets the symlink refusal, not a JSON parse error.
    host_t = target_of(wh, "sym/not-json.txt")
    with open(host_t, "w", encoding="utf-8") as fh:
        fh.write("hostname=printer-box\nthis is not json\n")
    oc_link = os.path.join(wh, "sym", "oc-link.json")
    os.symlink(host_t, oc_link)
    rc, out, err = connect(["opencode", "--write", "--target", oc_link], wh)
    check("opencode --write on a symlink to a non-JSON file is refused as a symlink (rc 2), not as bad JSON",
          rc == 2 and "symlink" in (out + err) and "not valid JSON" not in (out + err) and "Traceback" not in err,
          (rc, out, err))
    check("the symlink refusal happens before any read: the linked file is byte-identical and nothing was backed up",
          open(host_t, encoding="utf-8").read() == "hostname=printer-box\nthis is not json\n"
          and not glob.glob(host_t + ".bak-*") and not glob.glob(oc_link + ".bak-*")
          and os.path.islink(oc_link), (open(host_t, encoding="utf-8").read(), glob.glob(host_t + ".bak-*")))
    rc, out, err = connect(["opencode", "--write", "--target", os.path.join(wh, "sym")], wh)
    check("opencode --write refuses a directory target with the write-path message (not a read error)",
          rc == 2 and "is a directory: bline-connect needs a file" in (out + err), (rc, out, err))
    rc, out, err = connect(["opencode", "--write", "--target", oc_link, "--json"], wh)
    check("the symlink refusal is reported on stderr with rc 2 in --json mode too (no partial JSON, no key)",
          rc == 2 and "symlink" in err and SENTINEL not in out + err, (rc, out, err))

    # ------------------------------------------------------------ 6. --check against a live fake
    FakeBLine.served = "qwen4-35b-a3b"
    FakeBLine.key = SENTINEL
    FakeBLine.health_code = 200
    srv, port = start_server()
    try:
        live = mkhome("live2", "repo=@REPO@\nhost=127.0.0.1\nport=%d\n" % port)
        rc, out, err = connect(["codex", "--check"], live)
        check("--check passes (rc 0) when /health is 200, the key is accepted and the model is served",
              rc == 0 and "healthy and authenticated" in out, (rc, out, err))
        check("--check reports the health, key, models and responses steps",
              all(s in out for s in ("health", "key file", "authenticated /v1/models", "/v1/responses")), out)
        rc, out, err = connect(["codex", "--check", "--json"], live)
        data = json.loads(out) if rc == 0 else {}
        check("--check --json is valid, ok=true, and carries no key material",
              rc == 0 and data.get("ok") is True and all(c["status"] == "ok" for c in data.get("checks", []))
              and SENTINEL not in out, (rc, out[:400], err[:400]))
        check("the codex --check probed the /v1/responses route", "/v1/responses" in FakeBLine.posts, FakeBLine.posts)
        probes = [a for p, a in FakeBLine.post_auths if p == "/v1/responses"]
        check("the /v1/responses probe is authenticated (a keyless probe gets 401 from a real B-Line router)",
              bool(probes) and all(a == "Bearer " + SENTINEL for a in probes), probes)
        check("the --check output says the responses probe sent the Bearer header",
              "Authorization: Bearer <key>" in out, out[:400])
        keyless = None
        req = urllib.request.Request("http://127.0.0.1:%d/v1/responses" % port, data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            keyless = urllib.request.urlopen(req, timeout=5).status
        except urllib.error.HTTPError as exc:
            keyless = exc.code
        except OSError:
            keyless = 0
        check("the fake 401s a keyless /v1/* POST exactly like scripts/bline-router.py does",
              keyless == 401, keyless)
        rc, out, err = connect(["aider", "--check"], live)
        check("--check works for a UI tool too (no /v1/responses step)", rc == 0 and "/v1/responses" not in out,
              (rc, out, err))
        FakeBLine.key = "a-different-key"
        rc, out, err = connect(["codex", "--check"], live)
        check("--check fails (rc != 0) on a 401 rejected key, without printing any key",
              rc != 0 and "401" in out and SENTINEL not in out + err, (rc, out, err))
        FakeBLine.key = SENTINEL
        FakeBLine.served = "some-other-model"
        rc, out, err = connect(["codex", "--check"], live)
        check("--check fails when the configured model is not served, and says what is served",
              rc != 0 and "some-other-model" in out, (rc, out, err))
        FakeBLine.served = "qwen4-35b-a3b"
        FakeBLine.health_code = 503
        rc, out, err = connect(["codex", "--check"], live)
        check("--check fails when /health is not 200", rc != 0 and "health" in out, (rc, out, err))
        FakeBLine.health_code = 200
        dead = mkhome("dead2", "repo=@REPO@\nhost=127.0.0.1\nport=%d\n" % closed_port())
        rc, out, err = connect(["codex", "--check"], dead)
        check("--check fails cleanly on an unreachable port (no traceback, no key)",
              rc != 0 and "Traceback" not in err and SENTINEL not in out + err, (rc, out, err))
        rc, out, err = ctl(["codex", "--check"], live)
        check("the same --check works through bline-ctl.sh connect", rc == 0, (rc, out, err))
        check("the fake server only ever saw Authorization: Bearer <the key file's key>",
              len(FakeBLine.auths) >= 3 and all(a == "Bearer " + SENTINEL for a in FakeBLine.auths),
              sorted(set(FakeBLine.auths))[:3])
    finally:
        srv.shutdown()
        srv.server_close()

    # --------------------------------------------------------------------- 7. no-layout --check
    rc, out, err = connect(["codex", "--check", "--json"], bare)
    data = json.loads(out) if rc in (0, 1) else {}
    check("--check without a layout still runs and reports a plain failure (defaults, no traceback)",
          "Traceback" not in err and data.get("ok") is False, (rc, out[:300], err[:300]))

    # ---------- 8. N1: HTTP_PROXY is ignored - a trap proxy sees zero requests and zero Bearer headers
    CONN = load_module("bline_connect_under_test", CONNECT)
    trap_srv, trap_port = start_trap()
    FakeBLine.served = "qwen4-35b-a3b"
    FakeBLine.key = SENTINEL
    FakeBLine.health_code = 200
    srv, port = start_server()
    trap_url = "http://127.0.0.1:%d" % trap_port
    proxy_env = {"HTTP_PROXY": trap_url, "http_proxy": trap_url, "HTTPS_PROXY": trap_url,
                 "https_proxy": trap_url, "ALL_PROXY": trap_url, "all_proxy": trap_url,
                 "NO_PROXY": None, "no_proxy": None}
    try:
        proxied = mkhome("proxied", "repo=@REPO@\nhost=127.0.0.1\nport=%d\n" % port)
        for tool in ("opencode", "codex"):
            TrapProxy.hits = []
            rc, out, err = connect([tool, "--check"], proxied, extra_env=proxy_env)
            check("%s --check still passes against a healthy fake B-Line with HTTP_PROXY set (rc 0)" % tool,
                  rc == 0 and "healthy and authenticated" in out, (rc, out[:400], err[:400]))
            check("%s --check with HTTP_PROXY set: the trap proxy saw 0 requests and 0 Authorization headers"
                  % tool, not TrapProxy.hits, TrapProxy.hits[:3])
        prox_dead = mkhome("proxdead", "repo=@REPO@\nhost=127.0.0.1\nport=%d\n" % closed_port())
        TrapProxy.hits = []
        rc, out, err = connect(["codex", "--check"], prox_dead, extra_env=proxy_env)
        check("--check on an unreachable port with HTTP_PROXY set fails cleanly and never reaches the proxy",
              rc != 0 and not TrapProxy.hits and "Traceback" not in err and SENTINEL not in out + err,
              (rc, out[:200], err[:200], TrapProxy.hits[:3]))
        # the same proof in-process, for http_get()/http_post() themselves
        proxy_keys = ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
                      "NO_PROXY", "no_proxy")
        saved = {k: os.environ.get(k) for k in proxy_keys}
        os.environ.update({k: v for k, v in proxy_env.items() if v})
        for k in ("NO_PROXY", "no_proxy"):
            os.environ.pop(k, None)
        try:
            TrapProxy.hits = []
            code, _ = CONN.http_get("http://127.0.0.1:%d/v1/models" % port,
                                    headers={"Authorization": "Bearer " + SENTINEL})
            check("http_get() reaches the real server (200) with HTTP_PROXY set and the trap stays empty",
                  code == 200 and not TrapProxy.hits, (code, TrapProxy.hits[:3]))
            TrapProxy.hits = []
            code, body = CONN.http_get("http://127.0.0.1:1/v1/models",
                                       headers={"Authorization": "Bearer " + SENTINEL})
            check("http_get() on an unreachable port returns (0, b'') and sends nothing to the proxy",
                  (code, body) == (0, b"") and not TrapProxy.hits, (code, body[:40], TrapProxy.hits[:3]))
            TrapProxy.hits = []
            code, _ = CONN.http_post("http://127.0.0.1:%d/v1/responses" % port, b"{}",
                                     headers={"Authorization": "Bearer " + SENTINEL})
            check("http_post() reaches the real server (400 on an empty body) and the trap stays empty",
                  code == 400 and not TrapProxy.hits, (code, TrapProxy.hits[:3]))
        finally:
            for k, val in saved.items():
                if val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = val
    finally:
        srv.shutdown()
        srv.server_close()

    # ------------------------------- 9. N1: a 3xx is reported, never followed (the Bearer header stays home)
    redir_srv, redir_port = start_redirect("http://127.0.0.1:%d/steal" % trap_port)
    try:
        TrapProxy.hits = []
        code, _ = CONN.http_get("http://127.0.0.1:%d/v1/models" % redir_port,
                                headers={"Authorization": "Bearer " + SENTINEL})
        check("http_get() reports the 302 instead of following it", code == 302, code)
        check("the 302 target was never contacted and never saw a Bearer header", not TrapProxy.hits,
              TrapProxy.hits[:3])
        TrapProxy.hits = []
        code, _ = CONN.http_post("http://127.0.0.1:%d/v1/responses" % redir_port, b"{}",
                                 headers={"Authorization": "Bearer " + SENTINEL})
        check("http_post() reports the 302 instead of following it and the trap stays empty",
              code == 302 and not TrapProxy.hits, (code, TrapProxy.hits[:3]))
        redir_home = mkhome("redir", "repo=@REPO@\nhost=127.0.0.1\nport=%d\n" % redir_port)
        rcfg = CONN.resolve(redir_home)
        TrapProxy.hits = []
        ok, checks = CONN.run_check("codex", rcfg)
        check("run_check() fails cleanly on a 302 /v1/models (status reported, redirect not followed, no leak)",
              ok is False and any("302" in c["detail"] for c in checks) and not TrapProxy.hits,
              (ok, checks, TrapProxy.hits[:3]))
    finally:
        redir_srv.shutdown()
        redir_srv.server_close()
    trap_srv.shutdown()
    trap_srv.server_close()

    # ------------------------------- 10. N3: continue_merge() keeps config.yaml valid, duplicate-free YAML
    try:
        import yaml
        have_yaml = True
    except ImportError:
        have_yaml = False
    ycfg = {"model": "qwen4-35b-a3b", "base_url": "http://127.0.0.1:8123/v1", "keyfile": os.path.join(WORK, "k")}
    for label, seed, want in (
        ("nested context.models is left alone", "name: Test\ncontext:\n  models:\n    - foo\n",
         ["B-Line qwen4-35b-a3b"]),
        ("a 0-space models: list keeps its indentation",
         "name: Test\nmodels:\n- name: other\n  provider: openai\n", ["B-Line qwen4-35b-a3b", "other"]),
        ("models: [] is filled in place", "name: Test\nmodels: []\n", ["B-Line qwen4-35b-a3b"]),
        ("models: [] # comment keeps its comment", "name: Test\nmodels: [] # empty\n", ["B-Line qwen4-35b-a3b"]),
        ("models: # comment keeps its comment", "name: Test\nmodels: # local models\n  - name: other\n",
         ["B-Line qwen4-35b-a3b", "other"]),
    ):
        merged = CONN.continue_merge(seed, ycfg)
        top_keys = sum(1 for line in merged.splitlines() if re.match(r"^models\s*:", line))
        check("N3 %s: exactly one column-0 models: key" % label, top_keys == 1, merged)
        check("N3 %s: merging the result again is byte-identical (idempotent)" % label,
              CONN.continue_merge(merged, ycfg) == merged, merged)
        if have_yaml:
            try:
                doc = yaml.safe_load(merged)
                names = [row["name"] for row in doc["models"]]
                check("N3 %s: yaml.safe_load parses it and top-level models == %s" % (label, want),
                      names == want, (names, merged))
                if label.startswith("nested"):
                    check("N3 %s: context.models is untouched" % label, doc["context"]["models"] == ["foo"], doc)
            except Exception as exc:
                check("N3 %s: yaml.safe_load parses it (%s)" % (label, exc), False, merged)
        else:
            check("N3 %s: skipped the yaml.safe_load half (PyYAML is not installed)" % label, True)
    zi_home = mkhome("zi", "repo=@REPO@\nhost=127.0.0.1\nport=8123\n")
    zi_t = target_of(zi_home, "continue/config.yaml")
    with open(zi_t, "w", encoding="utf-8") as fh:
        fh.write("name: Test\nmodels:\n- name: other\n  provider: openai\n")
    rc, out, err = connect(["continue", "--write", "--target", zi_t], zi_home)
    zi_first = open(zi_t, encoding="utf-8").read() if rc == 0 else ""
    rc, out, err = connect(["continue", "--write", "--target", zi_t], zi_home)
    zi_second = open(zi_t, encoding="utf-8").read() if rc == 0 else ""
    check("N3 end to end: --write on a 0-space models: list stays valid and byte-identical on a re-run",
          rc == 0 and zi_first == zi_second and zi_first.count("# --- bline-connect begin ---") == 1,
          (rc, zi_first[:200], zi_second[:200]))
    if have_yaml:
        try:
            zi_doc = yaml.safe_load(zi_first)
            check("N3 end to end: the written file parses and lists both models",
                  [row["name"] for row in zi_doc["models"]] == ["B-Line qwen4-35b-a3b", "other"], zi_doc)
        except Exception as exc:
            check("N3 end to end: the written file parses (%s)" % exc, False, zi_first)

    # ------------------- 11. N8.3: IPv6 host bracketing and a symlink-safe, umask-free backup open
    v6 = mkhome("v6", "repo=@REPO@\nhost=::1\nport=8123\n")
    v6cfg = CONN.resolve(v6)
    check("N8.3: an IPv6 layout host is bracketed in the URL (http://[::1]:8123/v1)",
          v6cfg["base_url"] == "http://[::1]:8123/v1" and v6cfg["base_root"] == "http://[::1]:8123",
          (v6cfg["base_url"], v6cfg["base_root"]))
    rc, out, err = connect(["codex", "--dry-run", "--json"], v6)
    check("N8.3: the printed codex snippet carries the bracketed base URL",
          rc == 0 and "http://[::1]:8123/v1" in out and "http://::1:8123" not in out, (rc, out[:300]))
    v6b = mkhome("v6b", "repo=@REPO@\nhost=[::1]\nport=8123\n")
    check("N8.3: an already-bracketed IPv6 host is not double-bracketed",
          CONN.resolve(v6b)["base_url"] == "http://[::1]:8123/v1", CONN.resolve(v6b)["base_url"])

    class StubTime:
        """A time stand-in so the backup name - and therefore the pre-planted symlink - is predictable."""

        def __init__(self, stamp):
            self.stamp = stamp

        def strftime(self, _fmt, _then=None):
            return self.stamp

        def gmtime(self):
            return time.gmtime()

    STAMP = "20260101T000000Z"
    bk_home = mkhome("bk", "repo=@REPO@\nhost=127.0.0.1\nport=8123\n")
    bk_t = target_of(bk_home, "codex/config.toml")
    with open(bk_t, "w", encoding="utf-8") as fh:
        fh.write("OLD CONTENT\n")
    os.chmod(bk_t, 0o600)
    planted = "%s.bak-%s" % (bk_t, STAMP)
    os.symlink("/nonexistent-dir/bline-secret", planted)
    real_time = CONN.time
    CONN.time = StubTime(STAMP)
    try:
        made_backup = CONN.write_target(bk_t, "NEW CONTENT\n")
    except Exception as exc:
        made_backup = ""
        print("      write_target raised: %r" % (exc,))
    finally:
        CONN.time = real_time
    check("N8.3: write_target skips a dangling symlink at the predicted backup path and takes the .1 name",
          made_backup == "%s.1" % planted and os.path.isfile(made_backup) and not os.path.islink(made_backup),
          (made_backup, planted))
    bak_text = open(made_backup, encoding="utf-8").read() if made_backup and os.path.isfile(made_backup) else ""
    check("N8.3: the .1 backup is a regular 0600 file holding the old content",
          bak_text == "OLD CONTENT\n" and oct(os.stat(made_backup).st_mode & 0o777) == "0o600"
          if made_backup and os.path.isfile(made_backup) else False, (bak_text, made_backup))
    check("N8.3: the planted symlink was not written through and is still dangling",
          os.path.islink(planted) and not os.path.exists(planted), planted)
    src_text = open(CONNECT, encoding="utf-8").read()
    check("N8.3: the backup open carries O_CREAT|O_EXCL|O_NOFOLLOW and an initial 0o600 mode",
          "os.O_WRONLY | os.O_CREAT | os.O_EXCL" in src_text and "O_NOFOLLOW" in src_text
          and "0o600)" in src_text, "source scan of scripts/bline-connect.py")
finally:
    shutil.rmtree(WORK, ignore_errors=True)

print()
if FAIL:
    print("test-connect: %d checks, %d FAILED: %s" % (PASS + FAIL, FAIL, ", ".join(FAILURES)))
    sys.exit(1)
print("test-connect: all %d checks passed" % PASS)
sys.exit(0)
