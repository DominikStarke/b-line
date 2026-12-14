#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
# End-to-end tests for the transactional update (item 4, subtask 4.5): a real local bare git remote,
# a real bline-ctl.sh supervisor running fake serve scripts over fake-backend.py, and forced failures
# for every rollback trigger. Host only: no GPU, no network (file:// git), no sudo, 127.0.0.1 only.
#   PYTHONDONTWRITEBYTECODE=1 python3 -I tests/install/test-update-e2e.py [WORKDIR]
import hashlib, http.client, json, os, shutil, signal, socket, subprocess, sys, tarfile, tempfile, time
import atexit, urllib.request

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
FAKE_BACKEND = os.path.join(REPO, "tests", "install", "fake-backend.py")
KEY = "TESTKEY-DO-NOT-USE"          # the fixture key (rule: fixtures use this string only)
WORK = os.path.realpath(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="ux4-e2e-"))
os.makedirs(WORK, exist_ok=True)
PASS = FAIL = 0
STACKS = []                          # (ctl, home) of every stack started, for the cleanup trap


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS  %s" % name)
    else:
        FAIL += 1
        print("FAIL  %s" % name)


def sh(*args, **kw):
    return subprocess.run(args, capture_output=True, text=True, **kw)


def cleanup():
    for ctl, home in STACKS:
        subprocess.run([ctl, "stop"], env=dict(os.environ, BLINE_HOME=home), capture_output=True, timeout=120)


atexit.register(cleanup)


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def health(port, host="127.0.0.1"):
    try:
        c = http.client.HTTPConnection(host, port, timeout=2); c.request("GET", "/health")
        r = c.getresponse(); r.read(); c.close()
        return r.status == 200
    except OSError:
        return False


def wait_health(ports, t=30):
    end = time.time() + t
    while time.time() < end:
        if all(health(p) for p in ports):
            return True
        time.sleep(0.3)
    return False


def tree_sha(repo):
    """sha256 over the tracked files' names and contents (the "tree sha" the dry-run rule compares)."""
    files = sh("git", "-C", repo, "ls-files").stdout.split()
    h = hashlib.sha256()
    for f in sorted(files):
        h.update(f.encode())
        with open(os.path.join(repo, f), "rb") as fh:
            h.update(fh.read())
    return h.hexdigest()


def head_of(repo):
    return sh("git", "-C", repo, "rev-parse", "HEAD").stdout.strip()


def sha_file(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


SERVE_1CARD = """#!/usr/bin/env bash
# fake serve-1card.sh: as the real one it parses --api-key-file, rewrites the model settings file
# at start and runs fake-backend.py as the "engine". The crash hook is THIS build dir's .engine-mode
# file (planted by the fake build.sh): "crash" ends the process before the engine starts.
K=
while [ $# -gt 0 ]; do case $1 in --api-key-file) K=$2; shift ;; --kv-spill-dir) shift ;; --kv-spill-gib) shift ;; esac; shift; done
B=${BLINE_BUILD:?BLINE_BUILD must be set}
[ "$(cat "$B/.engine-mode" 2>/dev/null || echo ok)" != crash ] || { echo "fake engine crash at start" >&2; exit 3; }
mkdir -p models
cp models/presets/demo.env models/demo.env
exec python3 -I "$FAKE_BACKEND" --port "$PORT" --host "$HOST" --name "e2e-$PORT" --key-file "$K" --served demo-model
"""

BUILD_SH = """#!/usr/bin/env bash
# fake build.sh: honours BUILD like the real one; writes a fake engine tagged FAKE_ENGINE_TAG and a
# .engine-mode file ("crash" when the FAKE_NEW_CRASH marker exists). FAKE_BUILD_FAIL marker: exit 1.
# Also logs layout env vars to FAKE_ENV_DUMP if set and prints Ninja-style progress lines.
if [ -n "${FAKE_ENV_DUMP:-}" ]; then
  printf 'NEO=%s|ZE=%s|ONEAPI=%s|DNNL=%s\\n' "${NEO_DIR:-}" "${ZE_LOADER_DIR:-}" "${XEN_ONEAPI:-}" "${XEN_DNNL_ROOT:-}" > "$FAKE_ENV_DUMP"
fi
echo "-- Configuring done"
echo "[1/3] Building CXX object engine.o"
echo "[3/3] Linking CXX executable xenithium-server"
[ -n "${FAKE_BUILD_FAIL:-}" ] && [ -e "$FAKE_BUILD_FAIL" ] && { echo "fake compile error" >&2; exit 1; }
mkdir -p "$BUILD"
printf '%s' "${FAKE_ENGINE_TAG:-E1}" > "$BUILD/xenithium-server"
chmod +x "$BUILD/xenithium-server"
: > "$BUILD/.bline-prebuilt.json"
mode=ok
[ -n "${FAKE_NEW_CRASH:-}" ] && [ -e "$FAKE_NEW_CRASH" ] && mode=crash
printf '%s' "$mode" > "$BUILD/.engine-mode"
echo "100% tests passed, 0 tests failed out of 52"
"""

LOCK_HOLDER = """
import fcntl, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
with open(sys.argv[1], "w") as f:
    f.write(str(os.getpid()) + "\\n")
time.sleep(60)
"""


def setup_stack(name, cards=1, router=True):
    """A full fake B-Line: git repo + bare origin, BLINE_HOME with layout/key/meta, a build dir with
    the v1 engine, and the stack started through the real bline-ctl.sh. Returns the context dict."""
    w = os.path.join(WORK, name)
    repo = os.path.join(w, "repo")
    home = os.path.join(w, "home")
    bd = os.path.join(w, "build")
    os.makedirs(os.path.join(repo, "scripts", "b70"), exist_ok=True)
    os.makedirs(os.path.join(repo, "models", "presets"), exist_ok=True)
    os.makedirs(home, exist_ok=True)
    # the repo under test: the real control scripts, fake build/serve, a preset, a VERSION
    for f in ("bline-ctl.sh", "bline-update.py", "bline_update_lib.py", "bline_settings.py", "bline-router.py"):
        shutil.copy2(os.path.join(REPO, "scripts", f), os.path.join(repo, "scripts", f))
        os.chmod(os.path.join(repo, "scripts", f), 0o755)
    for f, content in (("b70/build.sh", BUILD_SH), ("b70/serve-1card.sh", SERVE_1CARD), ("b70/serve-2card.sh", SERVE_1CARD)):
        with open(os.path.join(repo, "scripts", f), "w") as fh:
            fh.write(content)
        os.chmod(os.path.join(repo, "scripts", f), 0o755)
    with open(os.path.join(repo, "scripts", "start-server.sh"), "w") as fh:
        fh.write("#!/bin/sh\n# fixture\nXEN_KNOWN_KEY=1\nXEN_PF_LOG=0\n")
    with open(os.path.join(repo, "models", "presets", "demo.env"), "w") as fh:
        fh.write("XEN_KNOWN_KEY=1\n")
    with open(os.path.join(repo, "VERSION"), "w") as fh:
        fh.write("v1\n")
    # git: seed -> bare origin -> working clone (file transport, no network)
    sh("git", "-C", repo, "init", "-q", "-b", "main")
    sh("git", "-C", repo, "config", "user.email", "t@t")
    sh("git", "-C", repo, "config", "user.name", "t")
    sh("git", "-C", repo, "add", "-A")
    sh("git", "-C", repo, "commit", "-qm", "v1")
    bare = os.path.join(w, "origin.git")
    sh("git", "clone", "-q", "--bare", repo, bare)
    work = os.path.join(w, "work")
    sh("git", "clone", "-q", bare, work)
    shutil.rmtree(repo)
    os.rename(work, repo)
    sh("git", "-C", repo, "config", "user.email", "t@t")
    sh("git", "-C", repo, "config", "user.name", "t")
    # a second clone: the "developer" machine whose pushes make the installed repo fall behind
    pusher = os.path.join(w, "pusher")
    sh("git", "clone", "-q", bare, pusher)
    sh("git", "-C", pusher, "config", "user.email", "t@t")
    sh("git", "-C", pusher, "config", "user.name", "t")
    # BLINE_HOME: key, copies.env, layout, the v1 engine, settings.meta
    keyfile = os.path.join(home, "api-key")
    with open(keyfile, "w") as fh:
        fh.write(KEY + "\n")
    os.chmod(keyfile, 0o600)
    open(os.path.join(home, "copies.env"), "w").write("")
    cport, rport = free_port(), free_port()
    with open(os.path.join(home, "layout"), "w") as fh:
        fh.write("repo=%s\nscripts=%s\nmodel=%s\ndrafter=\nkeyfile=%s\nhost=127.0.0.1\ncopy_host=127.0.0.1\n"
                 "port=%d\nspill_gib=off\nshare_host=0\nbuild=%s\n"
                 "copy copy1 0 %d -\n%s" % (repo, os.path.join(repo, "scripts"), os.path.join(w, "model"),
                                            keyfile, rport if router else cport, bd, cport,
                                            "router %d\n" % rport if router else ""))
    env = dict(os.environ, BLINE_BUILD=bd, FAKE_BACKEND=FAKE_BACKEND,
               FAKE_BUILD_FAIL=os.path.join(w, "build-fail"),
               FAKE_NEW_CRASH=os.path.join(w, "new-crash"), FAKE_ENGINE_TAG="E1")
    r = sh("bash", os.path.join(repo, "scripts", "b70", "build.sh"), env=dict(env, BUILD=bd))   # the v1 engine
    if r.returncode != 0 or not os.path.isfile(os.path.join(bd, "xenithium-server")):
        raise SystemExit("the fake v1 build failed: %s%s" % (r.stdout, r.stderr))
    ctx = {"w": w, "repo": repo, "home": home, "bd": bd, "bare": bare, "cport": cport, "rport": rport,
           "router": router, "keyfile": keyfile, "env": env, "calls": os.path.join(w, "calls.log"),
           "pusher": pusher}
    ctx["ctl"] = os.path.join(repo, "scripts", "bline-ctl.sh")
    ctx["updater"] = os.path.join(repo, "scripts", "bline-update.py")
    os.makedirs(os.path.join(home, "run"), exist_ok=True)
    init_meta = subprocess.run([sys.executable, "-I", os.path.join(repo, "scripts", "bline-update.py"),
                                "init-meta", "--bline-home", home, "--repo", repo],
                               capture_output=True, text=True, env=dict(env, PYTHONDONTWRITEBYTECODE="1"))
    ctx["meta_init"] = init_meta.returncode == 0
    # start the stack through the real bline-ctl.sh
    r = subprocess.run([ctx["ctl"], "start"], env=dict(env, BLINE_HOME=home, BLINE_TICK="1", BLINE_STAGGER="0",
                                                       BLINE_QUICK_DEATH="2", PYTHONDONTWRITEBYTECODE="1"),
                       capture_output=True, text=True)
    ctx["start_out"] = r.stdout + r.stderr
    ports = [cport] + ([rport] if router else [])
    ctx["up"] = wait_health(ports)
    ctx["sup_pid"] = open(os.path.join(home, "run", "supervisor.pid")).read().strip() if os.path.exists(
        os.path.join(home, "run", "supervisor.pid")) else ""
    STACKS.append((ctx["ctl"], home))
    return ctx


def push_v2(ctx, preset_change=True, ver="v2"):
    """Commit + push a new version FROM THE PUSHER CLONE (the developer machine), so the installed
    repo falls behind: a new VERSION and (optionally) a changed preset."""
    with open(os.path.join(ctx["pusher"], "VERSION"), "w") as fh:
        fh.write(ver + "\n")
    if preset_change:
        with open(os.path.join(ctx["pusher"], "models", "presets", "demo.env"), "w") as fh:
            fh.write("XEN_KNOWN_KEY=1\nXEN_KNOWN_KEY_V2=2\n")
    sh("git", "-C", ctx["pusher"], "commit", "-aqm", ver)
    sh("git", "-C", ctx["pusher"], "push", "-q", "origin", "HEAD")
    return head_of(ctx["pusher"])


def run_update(ctx, args, env_extra=None, timeout=240):
    env = dict(ctx["env"], BLINE_HOME=ctx["home"], BLINE_WAIT="12", BLINE_TICK="1", BLINE_STAGGER="0",
               BLINE_QUICK_DEATH="2", BLINE_STOP_WAIT="5", FAKE_BACKEND=FAKE_BACKEND,
               PYTHONDONTWRITEBYTECODE="1")
    if env_extra:
        env.update(env_extra)
    p = subprocess.run([sys.executable, "-I", ctx["updater"], "update", "--bline-home", ctx["home"],
                        "--repo", ctx["repo"], "--yes"] + list(args),
                       capture_output=True, text=True, env=env, timeout=timeout)
    if os.environ.get("E2E_DEBUG"):
        print("DEBUG update args=%s rc=%d\n---\n%s\n---" % (args, p.returncode, (p.stdout + p.stderr)[-2500:]), flush=True)
    return p.returncode, p.stdout + p.stderr


def smoke_ok(ctx, timeout=30):
    """The old stack really answers: authenticated chat 200 with a non-empty answer (the key is
    read here into memory only, as the smoke test does)."""
    base = ctx["rport"] if ctx["router"] else ctx["cport"]
    host = "127.0.0.1"
    try:
        with open(ctx["keyfile"]) as f:
            key = f.read().strip()
        req = urllib.request.Request("http://%s:%d/v1/chat/completions" % (host, base),
                                     data=json.dumps({"model": "demo-model",
                                                      "messages": [{"role": "user", "content": "hi"}],
                                                      "max_tokens": 8}).encode(),
                                     headers={"Authorization": "Bearer " + key,
                                              "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status != 200:
                return False
            d = json.loads(r.read())
            return bool(d.get("choices", [{}])[0].get("message", {}).get("content"))
    except (OSError, ValueError, KeyError, IndexError):
        return False


def backups_of(ctx):
    b = os.path.join(ctx["home"], "backups")
    return sorted(os.listdir(b)) if os.path.isdir(b) else []


print("== e2e: the fake stack itself")
ctx = setup_stack("base")
check("stack: starts through bline-ctl.sh, every port healthy, init-meta ok",
      ctx["up"] and ctx["meta_init"] and ctx["sup_pid"].isdigit())
check("stack: the v1 engine is in place", open(os.path.join(ctx["bd"], "xenithium-server")).read() == "E1")
check("stack: an up-to-date update exits 0 and restarts nothing",
      run_update(ctx, [])[0] == 0 and open(os.path.join(ctx["home"], "run", "supervisor.pid")).read().strip() == ctx["sup_pid"])

print("== e2e 2: --check and --dry-run report, change nothing")
v2 = push_v2(ctx)
tree_before = tree_sha(ctx["repo"])
rc, out = run_update(ctx, ["--check"])
check("--check: reports the new commit range, exit 0", rc == 0 and "1 new commit" in out)
rc, out = run_update(ctx, ["--dry-run"])
check("--dry-run: plans, says nothing was changed, exit 0", rc == 0 and "nothing was changed" in out)
check("--check/--dry-run: the tree is byte-identical and no backup was made",
      tree_sha(ctx["repo"]) == tree_before and not backups_of(ctx))

print("== e2e 3: the successful git update")
rc, out = run_update(ctx, [], env_extra={"FAKE_ENGINE_TAG": "E2"})
check("update: exit 0, 'updated to' and the smoke test passed",
      rc == 0 and "updated to" in out and "smoke test" in out)
check("update: HEAD is v2, the engine binary is the new one", head_of(ctx["repo"]) == v2
      and open(os.path.join(ctx["bd"], "xenithium-server")).read() == "E2")
check("update: a snapshot was kept and recorded as the last success",
      len(backups_of(ctx)) >= 1
      and open(os.path.join(ctx["home"], "backups", "last-successful-update")).read().strip() in backups_of(ctx))
check("update: the stack runs the new version (healthy, answers)",
      wait_health([ctx["cport"]] + ([ctx["rport"]] if ctx["router"] else [])) and smoke_ok(ctx))
check("update: the API key is nowhere in the output, logs or backups",
      KEY not in out and KEY not in sh("bash", "-c", "cat %s/logs/*.log 2>/dev/null" % ctx["home"]).stdout
      and KEY not in sh("bash", "-c", "grep -rI '%s' %s 2>/dev/null" % (KEY, os.path.join(ctx["home"], "backups"))).stdout)

print("== e2e 10: a preset change in the update warns, reset-settings fixes it")
def run_cli(ctx, *args):
    p = subprocess.run([sys.executable, "-I", ctx["updater"]] + list(args) +
                       ["--bline-home", ctx["home"], "--repo", ctx["repo"]],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL,
                       env=dict(ctx["env"], PYTHONDONTWRITEBYTECODE="1"))
    return p.returncode, p.stdout + p.stderr


rc, out = run_cli(ctx, "check-settings")
check("check-settings after the update: the drifted override warns", "warn" in out and "demo.env" in out)
rc, out = run_cli(ctx, "reset-settings", "--dry-run")
check("reset-settings --dry-run: plans, changes nothing", rc == 0 and "nothing was changed" in out)
rc, out = run_cli(ctx, "reset-settings", "--yes")
models_demo = os.path.join(ctx["repo"], "models", "demo.env")
check("reset-settings --yes: the preset-backed override is removed", rc == 0 and not os.path.exists(models_demo))
rc, out = run_cli(ctx, "check-settings", "--quiet-ok")
check("check-settings after the reset: silent again", rc == 0 and out.strip() == "")

print("== e2e 4/5: dirty tree and diverged history are refused, servers untouched")
sup_before = open(os.path.join(ctx["home"], "run", "supervisor.pid")).read().strip()
with open(os.path.join(ctx["repo"], "VERSION"), "a") as fh:
    fh.write("# dirty\n")
rc, out = run_update(ctx, [])
check("dirty tracked file: exit 2 with the exact refusal", rc == 2 and "uncommitted changes" in out)
sh("git", "-C", ctx["repo"], "checkout", "-q", "--", "VERSION")
# a true divergence: the remote has a commit this checkout does not have, AND this checkout has one
# the remote does not have (a local-only-ahead repo is just "already up to date", not a refusal)
push_v2(ctx, preset_change=False, ver="v2-remote")
with open(os.path.join(ctx["repo"], "VERSION"), "w") as fh:
    fh.write("v2-local\n")
sh("git", "-C", ctx["repo"], "commit", "-aqm", "local v2")
rc, out = run_update(ctx, [])
check("diverged history: exit 2, the tree unchanged", rc == 2 and "diverged" in out
      and open(os.path.join(ctx["repo"], "VERSION")).read() == "v2-local\n")
sh("git", "-C", ctx["repo"], "reset", "-q", "--hard", v2)
check("refusals left the running stack alone",
      open(os.path.join(ctx["home"], "run", "supervisor.pid")).read().strip() == sup_before)

print("== e2e 6: a failed engine build rolls the code back, servers never stop")
sup_before = open(os.path.join(ctx["home"], "run", "supervisor.pid")).read().strip()
before_head = head_of(ctx["repo"])
push_v2(ctx, preset_change=False, ver="v3")              # a new commit so the update really applies
fail_marker = os.path.join(ctx["w"], "build-fail-touch")
open(fail_marker, "w").close()
rc, out = run_update(ctx, [], env_extra={"FAKE_BUILD_FAIL": fail_marker, "FAKE_ENGINE_TAG": "E3"})
check("failed build: exit 1, plain message", rc == 1 and "building the new engine failed" in out)
check("failed build: the running servers were never stopped (same supervisor pid)",
      open(os.path.join(ctx["home"], "run", "supervisor.pid")).read().strip() == sup_before)
check("failed build: HEAD and the engine binary are back, no staged dir",
      head_of(ctx["repo"]) == before_head and open(os.path.join(ctx["bd"], "xenithium-server")).read() == "E2"
      and not os.path.exists(ctx["bd"] + ".new"))
os.remove(fail_marker)

print("== e2e 7: the new engine crashing at start rolls back and the old stack is healthy")
v1 = head_of(ctx["repo"])
touch = os.path.join(ctx["w"], "new-crash")
open(touch, "w").close()
rc, out = run_update(ctx, [], env_extra={"FAKE_NEW_CRASH": touch, "FAKE_ENGINE_TAG": "E4"})
check("crash at start: exit 1, rolled back cleanly", rc == 1 and "rolled back cleanly" in out)
check("crash at start: HEAD is back and the old engine binary is in place",
      head_of(ctx["repo"]) == v1 and open(os.path.join(ctx["bd"], "xenithium-server")).read() == "E2")
check("crash at start: the old stack answers /health and a real question again",
      wait_health([ctx["cport"]] + ([ctx["rport"]] if ctx["router"] else [])) and smoke_ok(ctx))
os.remove(touch)

print("== e2e 8: every smoke-test failure triggers the rollback")
for hook, want in (("FAKE_SMOKE_500", "HTTP 500"), ("FAKE_SMOKE_EMPTY", "no answer text")):
    v1 = head_of(ctx["repo"])
    hp = os.path.join(ctx["w"], "hook-" + hook)
    open(hp, "w").close()
    rc, out = run_update(ctx, [], env_extra={hook: hp, "FAKE_ENGINE_TAG": "E5"})
    os.remove(hp)
    ok_rollback = (rc == 1 and want in out and head_of(ctx["repo"]) == v1
                   and open(os.path.join(ctx["bd"], "xenithium-server")).read() == "E2"
                   and wait_health([ctx["cport"]] + ([ctx["rport"]] if ctx["router"] else []))
                   and smoke_ok(ctx))
    check("%s: exit 1, the right reason, old code+engine back, old stack healthy" % hook, ok_rollback)
# the no-401 hook answers the keyless /v1/models on the BACKEND; the router enforces the key itself,
# so this one needs a stack without a router to be observable
nctx = setup_stack("no401", router=False)
push_v2(nctx, preset_change=False)
nv1 = head_of(nctx["repo"])                        # the repo is still at v1; nv1 is what rollback restores
hp = os.path.join(nctx["w"], "hook-401")
open(hp, "w").close()
rc, out = run_update(nctx, [], env_extra={"FAKE_NO_401": hp, "FAKE_ENGINE_TAG": "E5"})
os.remove(hp)
check("FAKE_NO_401: exit 1, the right reason, old code+engine back, old stack healthy",
      rc == 1 and "expected 401" in out and head_of(nctx["repo"]) == nv1
      and open(os.path.join(nctx["bd"], "xenithium-server")).read() == "E1"
      and wait_health([nctx["cport"]]) and smoke_ok(nctx))

print("== e2e 9: tarball update succeeds; a smoke failure on it rolls back")
tctx = setup_stack("tar", router=False)                # a fresh stack keeps the tarball story clean
check("tarball stack: starts and serves", tctx["up"])
push_v2(tctx, preset_change=False)
# the tarball carries a scripts change no git commit has, so "the tarball was applied" is observable
# and cannot be confused with a git update
with open(os.path.join(tctx["pusher"], "scripts", "bline-ctl.sh"), "a") as fh:
    fh.write("\n# tarball marker v2\n")
tar = os.path.join(tctx["w"], "rel-v2.tar")
with tarfile.open(tar, "w") as tf:
    for root, dirs, files in os.walk(tctx["pusher"]):
        dirs[:] = [d for d in dirs if d != ".git"]
        for fn in files:
            full = os.path.join(root, fn)
            ti = tf.gettarinfo(full, "bline-2.0/" + os.path.relpath(full, tctx["pusher"]))
            with open(full, "rb") as fh:
                tf.addfile(ti, fh)
rc, out = run_update(tctx, ["--from-tarball", tar, "--tarball-sha256=" + sha_file(tar)],
                     env_extra={"FAKE_ENGINE_TAG": "E6"})
check("tarball: verified tarball applies, exit 0, smoke passed",
      rc == 0 and "updated from" in out
      and open(os.path.join(tctx["repo"], "scripts", "bline-ctl.sh")).read().endswith("# tarball marker v2\n"))
sh("git", "-C", tctx["repo"], "commit", "-aqm", "tarball v2")   # the tree must be clean for the next update
bin_before = sha_file(os.path.join(tctx["bd"], "xenithium-server"))
hp = os.path.join(tctx["w"], "hook-tar")
open(hp, "w").close()
rc, out = run_update(tctx, ["--from-tarball", tar, "--tarball-sha256=" + sha_file(tar)],
                     env_extra={"FAKE_ENGINE_TAG": "E7", "FAKE_SMOKE_500": hp})
os.remove(hp)
check("tarball + smoke failure: exit 1, HTTP 500 named, engine restored, stack healthy",
      rc == 1 and "HTTP 500" in out
      and sha_file(os.path.join(tctx["bd"], "xenithium-server")) == bin_before
      and wait_health([tctx["cport"]]))

print("== e2e 12: the disk preflight refuses before anything changes")
sup_before = open(os.path.join(ctx["home"], "run", "supervisor.pid")).read().strip()
tree_before = tree_sha(ctx["repo"])
backups_before = len(backups_of(ctx))
rc, out = run_update(ctx, [], env_extra={"BLINE_FAKE_DISK_GB": "1"})
check("disk preflight: exit 2 naming the numbers", rc == 2 and "GiB free" in out and "need" in out)
check("disk preflight: tree and servers untouched, no new snapshot",
      tree_sha(ctx["repo"]) == tree_before
      and open(os.path.join(ctx["home"], "run", "supervisor.pid")).read().strip() == sup_before
      and len(backups_of(ctx)) == backups_before)

print("== e2e 13: --no-restart swaps code and binaries without stopping the servers")
sup_before = open(os.path.join(ctx["home"], "run", "supervisor.pid")).read().strip()
rc, out = run_update(ctx, ["--no-restart"], env_extra={"FAKE_ENGINE_TAG": "E8"})
check("--no-restart: exit 0, says to restart to activate",
      rc == 0 and "restart' to activate" in out)
check("--no-restart: the supervisor was never stopped (same pid) and the stack still answers",
      open(os.path.join(ctx["home"], "run", "supervisor.pid")).read().strip() == sup_before
      and wait_health([ctx["cport"]] + ([ctx["rport"]] if ctx["router"] else []), t=10))
check("--no-restart: the new code and the new engine binary are in place",
      open(os.path.join(ctx["repo"], "VERSION")).read() == "v3\n"
      and open(os.path.join(ctx["bd"], "xenithium-server")).read() == "E8")

print("== e2e 0/14: lock contention and backup pruning")
lock = os.path.join(ctx["home"], "run", "update.lock")
if os.path.exists(lock):
    os.remove(lock)                                 # a pid written by an earlier run must not be picked up
holder = subprocess.Popen([sys.executable, "-c", LOCK_HOLDER, lock], stdout=subprocess.DEVNULL)
for _ in range(50):
    try:
        if open(lock).read().strip() == str(holder.pid):
            break
    except OSError:
        pass
    time.sleep(0.1)
holder_pid = str(holder.pid)
rc, out = run_update(ctx, [])
check("lock contention: exit 2 naming the holder PID", rc == 2 and holder_pid in out)
holder.send_signal(signal.SIGKILL)
holder.wait()
rc, out = run_update(ctx, [])
check("leftover lock file with a dead holder is reclaimed (update proceeds)", rc == 0)
push_v2(ctx, preset_change=False, ver="v4")             # a new commit so the update runs and prunes
bdir = os.path.join(ctx["home"], "backups")
old = ["update-20200101T00000%dZ" % i for i in range(1, 5)]
for n in old:
    os.makedirs(os.path.join(bdir, n), exist_ok=True)
rc, out = run_update(ctx, ["--keep-backups", "1"])
left = backups_of(ctx)
dirs = [d for d in left if os.path.isdir(os.path.join(bdir, d))]
marker_after = open(os.path.join(bdir, "last-successful-update")).read().strip()
upd = sorted(d for d in dirs if d.startswith("update-"))
check("prune_backups: the recorded success and the newest stay, the old ones go",
      rc == 0 and marker_after in dirs and marker_after == upd[-1]
      and all(n not in dirs for n in old) and len(dirs) <= 2)

print("== e2e 15: custom NEO_DIR/ZE_LOADER_DIR/XEN_ONEAPI/XEN_DNNL_ROOT in layout + streamed build progress log")
with open(os.path.join(ctx["home"], "layout"), "a") as fh:
    fh.write("neo_dir=/custom/neo-26.44.40734.8\nze_loader=/custom/ze-1.34.0\nxen_oneapi=/custom/oneapi/2026.2\nxen_dnnl_root=/custom/dnnl\n")
push_v2(ctx, preset_change=False, ver="v5")
env_file = os.path.join(ctx["w"], "build-env.txt")
rc, out = run_update(ctx, [], env_extra={"FAKE_ENGINE_TAG": "E9", "FAKE_ENV_DUMP": env_file})
ulog = os.path.join(ctx["home"], "logs", "update-build.log")
check("layout env propagation: build.sh received NEO_DIR, ZE_LOADER_DIR, XEN_ONEAPI and XEN_DNNL_ROOT",
      rc == 0 and os.path.isfile(env_file)
      and open(env_file).read().strip() == "NEO=/custom/neo-26.44.40734.8|ZE=/custom/ze-1.34.0|ONEAPI=/custom/oneapi/2026.2|DNNL=/custom/dnnl")
check("build progress: streamed [build] target progress + full output teed to $BLINE_HOME/logs/update-build.log",
      "[build] 1/3 targets" in out and "[build] 3/3 targets" in out
      and os.path.isfile(ulog) and "[3/3] Linking CXX executable" in open(ulog).read())

print()
print("%d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
