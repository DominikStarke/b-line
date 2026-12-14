#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#
# bline_update_lib.py - the transactional update engine behind "scripts/bline-ctl.sh update"
# (docs/install.md, "Updating B-Line"). Imported by scripts/bline-update.py; standard library only.
# The API key is read from the key file into memory only and never printed, logged or snapshotted.
import collections, fcntl, fnmatch, hashlib, http.client, json, os, re, shutil, subprocess, sys, tarfile, time, urllib.error, urllib.request

EXIT_OK, EXIT_FAILED, EXIT_PREFLIGHT, EXIT_UNHEALTHY, EXIT_ROLLBACK_ERROR = 0, 1, 2, 3, 4
GIB = 1024 ** 3
UPDATE_DIRS = ("update-", "settings-")          # both backup families prune_backups covers
ENGINE_NAMES = ("xenithium-server", "xenithium-probe", "libxenithium_kernels_xl.so", ".bline-prebuilt.json")


class UpdateError(Exception):
    """A failure with a plain-English message; code is the exit code cmd_update returns."""

    def __init__(self, msg, code=EXIT_FAILED):
        super().__init__(msg)
        self.code = code


def emit(kind, msg):
    print("%-5s %s" % (kind, msg), flush=True)


def git(repo, *args):
    """git -C repo ... : (rc, stdout-stripped). A git failure is returned, never raised."""
    rc, out, _err = git_full(repo, *args)
    return rc, out


def git_full(repo, *args):
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def is_git_repo(repo):
    return os.path.isdir(os.path.join(repo, ".git"))


def read_layout(path):
    """$BLINE_HOME/layout -> {"copies": [[name, cards, port, nodes]], "router_port": str|None, key=value...}"""
    lay = {"copies": [], "router_port": None}
    try:
        with open(path) as f:
            for line in f:
                line = line.rstrip("\n")
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "copy":
                    lay["copies"].append(parts[1:])
                elif len(parts) >= 2 and parts[0] == "router":
                    lay["router_port"] = parts[1]
                elif "=" in line:
                    k, v = line.split("=", 1)
                    lay[k] = v
    except OSError:
        pass
    return lay


def current_version(repo):
    """The version of this checkout: git HEAD sha, else the repo's VERSION file, else $BLINE_BAKED_REV."""
    rc, sha = git(repo, "rev-parse", "HEAD")
    if rc == 0 and re.fullmatch(r"[0-9a-f]{7,40}", sha):
        return sha
    try:
        with open(os.path.join(repo, "VERSION")) as f:
            v = f.read().strip()
        if v:
            return v
    except OSError:
        pass
    return os.environ.get("BLINE_BAKED_REV", "")


def check_repo_clean(repo):
    """(clean, message): clean is False only for modified tracked files, with the exact refusal message."""
    rc, out = git(repo, "status", "--porcelain", "--untracked-files=no")
    if rc != 0:
        return False, "git status failed in %s (is it a git repository?)" % repo
    if out:
        return False, "uncommitted changes in %s; commit or stash them before updating" % repo
    return True, ""


def free_gib(path):
    """GiB free at path. BLINE_FAKE_DISK_GB (test hook, as in install.sh) overrides the real number."""
    fake = os.environ.get("BLINE_FAKE_DISK_GB")
    if fake:
        try:
            return float(fake)
        except ValueError:
            pass
    return shutil.disk_usage(path).free / GIB


def dir_bytes(path):
    """Bytes in the regular files under path (0 when it does not exist or is a file's parent)."""
    total = 0
    if os.path.isdir(path):
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += os.lstat(os.path.join(root, name)).st_blocks * 512
                except OSError:
                    pass
    elif os.path.isfile(path):
        try:
            total = os.lstat(path).st_blocks * 512
        except OSError:
            pass
    return total


def check_free_disk(path, need_gib, detail=""):
    """(ok, message): ok when free >= need_gib at path; the message names every number."""
    have = free_gib(path)
    if have >= need_gib:
        return True, ""
    return False, ("not enough disk at %s: %.1f GiB free, need %.1f GiB (%s + 2 GiB spare); "
                   "free space or point BLINE_HOME at a bigger disk" % (path, have, need_gib, detail))


def acquire_update_lock(bline_home):
    """Non-blocking flock on $BLINE_HOME/run/update.lock; returns the fd (keep it for the whole run).
    The holder's PID is written into the lock file after acquiring. On contention the holding PID is
    printed and UpdateError(2) is raised. A leftover lock file whose holder died is reclaimed by
    flock semantics: the file stays, the lock is free."""
    run = os.path.join(bline_home, "run")
    os.makedirs(run, exist_ok=True)
    path = os.path.join(run, "update.lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        pid = ""
        try:
            with open(path) as f:
                pid = f.read().strip()
        except OSError:
            pass
        os.close(fd)
        holder = " (pid %s)" % pid if pid else ""
        raise UpdateError("another update is already running%s; wait for it, then run again (lock %s)"
                          % (holder, path), EXIT_PREFLIGHT)
    os.ftruncate(fd, 0)
    os.write(fd, ("%d\n" % os.getpid()).encode())
    os.fsync(fd)
    return fd


def proc_tagged(pidfile, name, bline_home):
    """True when the PID in pidfile is alive and carries BLINE_TAG=<bline_home>:<name> (bline-ctl's rule)."""
    try:
        with open(pidfile) as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return False
    try:
        with open("/proc/%d/environ" % pid, "rb") as f:
            env = f.read().split(b"\0")
    except OSError:
        return False
    want = ("BLINE_TAG=%s:%s" % (bline_home, name)).encode()
    return any(e == want for e in env)


def was_running(bline_home):
    return proc_tagged(os.path.join(bline_home, "run", "supervisor.pid"), "supervisor", bline_home)


def snapshot_engine_files(build_dir):
    """The engine file names a snapshot must keep (what stage/swap can change)."""
    out = []
    if os.path.isdir(build_dir):
        for name in sorted(os.listdir(build_dir)):
            if name in ENGINE_NAMES or fnmatch.fnmatch(name, "xenithium-*") or fnmatch.fnmatch(name, "libxenithium_kernels*.so"):
                src = os.path.join(build_dir, name)
                if os.path.isfile(src):
                    out.append(name)
    return out


def _unique_backup_dir(bline_home, prefix, stamp):
    """backups/<prefix><stamp>, with -1, -2, ... appended when a backup with that stamp exists already
    (two updates in the same second must never share, let alone overwrite, a backup)."""
    base = os.path.join(bline_home, "backups")
    os.makedirs(base, exist_ok=True)
    cand = os.path.join(base, prefix + stamp)
    n = 0
    while os.path.exists(cand):
        n += 1
        cand = os.path.join(base, "%s%s-%d" % (prefix, stamp, n))
    return cand


def create_snapshot(bline_home, repo, build_dir, layout_path, was_run, stamp=None):
    """Everything an update can change, copied into $BLINE_HOME/backups/update-<stamp>/ BEFORE any
    mutation. Returns (snapshot_dir, meta). meta.json records what ran and what rollback must restore."""
    stamp = stamp or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    snap = _unique_backup_dir(bline_home, "update-", stamp)
    os.makedirs(snap, exist_ok=True)
    clean, _ = check_repo_clean(repo) if is_git_repo(repo) else (True, "")
    meta = {"stamp": stamp,
            "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "repo": repo, "build_dir": build_dir, "layout": layout_path,
            "was_running": bool(was_run), "git": is_git_repo(repo),
            "commit": current_version(repo), "repo_clean": clean}
    for name in ("layout", "state", "copies.env", "settings.meta", "meta.json"):
        src = os.path.join(bline_home, name)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(snap, name))
    files = snapshot_engine_files(build_dir)
    meta["build_files"] = files if os.path.isdir(build_dir) else None
    if files:
        dst = os.path.join(snap, "build")
        os.makedirs(dst, exist_ok=True)
        for name in files:
            shutil.copy2(os.path.join(build_dir, name), os.path.join(dst, name))
    if not meta["git"]:
        # a tarball install: the code itself is what the update replaces, so it is snapshotted too
        os.makedirs(os.path.join(snap, "repo"), exist_ok=True)
        for rel in ("scripts", os.path.join("models", "presets")):
            src = os.path.join(repo, *rel.split(os.sep))
            if os.path.isdir(src):
                shutil.copytree(src, os.path.join(snap, "repo", *rel.split(os.sep)))
    with open(os.path.join(snap, "meta.json"), "w") as f:
        json.dump(meta, f, indent=1, sort_keys=True)
    return snap, meta


def load_snapshot(snap):
    try:
        with open(os.path.join(snap, "meta.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


# ---- part 2: apply (git / tarball) and rollback -------------------------------------------------------------------
def git_update_target(repo):
    """(remote, branch) to update from: BLINE_UPDATE_REMOTE (default origin) and BLINE_UPDATE_BRANCH
    (default: the current upstream branch)."""
    remote = os.environ.get("BLINE_UPDATE_REMOTE", "origin")
    branch = os.environ.get("BLINE_UPDATE_BRANCH", "")
    if not branch:
        rc, up = git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        if rc == 0 and "/" in up:
            branch = up.split("/", 1)[1]
    if not branch:
        raise UpdateError("no upstream branch for %s: set BLINE_UPDATE_REMOTE and BLINE_UPDATE_BRANCH, "
                          "or give the checkout an upstream" % repo, EXIT_PREFLIGHT)
    return remote, branch


def git_ahead(repo):
    """Commits the fetched remote tip has over HEAD (after a fetch); None when it cannot be determined."""
    rc, out = git(repo, "rev-list", "--count", "HEAD..FETCH_HEAD")
    return int(out) if rc == 0 and out.isdigit() else None


def apply_git_update(repo, remote=None, branch=None, do_fetch=True):
    """git fetch -> fast-forward check -> merge --ff-only. The tree changes only on a fast-forward;
    a diverged history is a refusal (exit 2), never a merge. do_fetch=False skips the fetch (the
    caller fetched already and FETCH_HEAD is current)."""
    remote, branch = git_update_target(repo) if not remote or not branch else (remote, branch)
    if do_fetch:
        rc, _out, err = git_full(repo, "fetch", remote, branch)
        if rc != 0:
            raise UpdateError("git fetch %s %s failed (no network, or the remote moved): %s" % (remote, branch, err),
                              EXIT_FAILED)
    rc, _ = git(repo, "merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD")
    if rc != 0:
        raise UpdateError("the %s/%s history has diverged from the local one; merge or reset it by hand, "
                          "then update again (nothing was changed)" % (remote, branch), EXIT_PREFLIGHT)
    rc, err = git(repo, "merge", "--ff-only", "FETCH_HEAD")
    if rc != 0:
        raise UpdateError("git merge --ff-only failed: %s" % err, EXIT_FAILED)


def safe_extract_tar(tar_path, dest):
    """Extract a release tarball into dest. Refuses members that could escape or carry risk: absolute
    paths, "..", symlinks, hardlinks, device/fifo nodes, NUL bytes. The stdlib "data" filter is a
    second guard behind these checks."""
    with tarfile.open(tar_path) as t:
        for m in t.getmembers():
            name = m.name
            if "\0" in name:
                raise UpdateError("tarball member with a NUL byte in its name refused", EXIT_PREFLIGHT)
            if name.startswith("/") or os.path.isabs(name):
                raise UpdateError("tarball member %r: absolute path refused" % name, EXIT_PREFLIGHT)
            norm = os.path.normpath(name)
            if norm == ".." or norm.startswith("../"):
                raise UpdateError("tarball member %r: path traversal refused" % name, EXIT_PREFLIGHT)
            if m.issym() or m.islnk():
                raise UpdateError("tarball member %r: symlink or hardlink refused" % name, EXIT_PREFLIGHT)
            if m.isdev() or m.isfifo():
                raise UpdateError("tarball member %r: device node refused" % name, EXIT_PREFLIGHT)
        t.extractall(dest, filter="data")


def fetch_tarball(src, tmp_dir):
    """An http(s) URL is downloaded into tmp_dir (with a timeout); a local path is returned as it is."""
    if re.match(r"^https?://", src):
        os.makedirs(tmp_dir, exist_ok=True)
        dest = os.path.join(tmp_dir, "release-tarball")
        try:
            with urllib.request.urlopen(src, timeout=60) as r, open(dest, "wb") as f:
                shutil.copyfileobj(r, f)
        except OSError as e:
            raise UpdateError("downloading %s failed: %s" % (src, e), EXIT_PREFLIGHT)
        return dest
    if not os.path.isfile(src):
        raise UpdateError("tarball %s not found" % src, EXIT_PREFLIGHT)
    return src


def _swap_tree(root, repo, rel):
    """Atomically replace repo/<rel> with root/<rel>; the old tree is kept as <rel>.old (same file system)."""
    src = os.path.join(root, *rel.split(os.sep))
    if not os.path.isdir(src):
        raise UpdateError("the tarball does not contain %s; refusing a partial update" % rel, EXIT_PREFLIGHT)
    dst = os.path.join(repo, *rel.split(os.sep))
    old = dst + ".old"
    if os.path.lexists(old):
        shutil.rmtree(old) if os.path.isdir(old) and not os.path.islink(old) else os.remove(old)
    if os.path.isdir(dst):
        os.rename(dst, old)
    try:
        os.rename(src, dst)
    except OSError:
        if os.path.isdir(old) and not os.path.islink(old):
            os.rename(old, dst)
        raise
    return old


def apply_tarball_update(tar_path, repo, expected_sha=None):
    """Verify the tarball's sha256 (required for URLs, warned for local paths), safe-extract it into a
    staging folder inside the repo, and atomically swap scripts/ and models/presets/. Returns the list
    of the replaced ".old" trees (the caller removes them once the update is verified)."""
    if re.match(r"^https?://", tar_path) and not expected_sha:
        raise UpdateError("--tarball-sha256=HEX is required for a URL tarball (a mirror can be mutable); "
                          "re-run with the pinned checksum", EXIT_PREFLIGHT)
    if not expected_sha:
        emit("warn", "no --tarball-sha256 given for the local tarball: extracting without verification")
    else:
        got = sha256_file(tar_path)
        if got.lower() != expected_sha.lower():
            raise UpdateError("tarball sha256 %s... does not match the expected %s...; refusing to extract"
                              % (got[:12], expected_sha[:12]), EXIT_PREFLIGHT)
    stage = os.path.join(repo, ".bline-update-%d" % os.getpid())
    os.makedirs(stage, exist_ok=True)
    olds = []
    try:
        safe_extract_tar(tar_path, stage)
        entries = [n for n in os.listdir(stage) if not n.startswith(".")]
        root = os.path.join(stage, entries[0]) if len(entries) == 1 and os.path.isdir(os.path.join(stage, entries[0])) else stage
        for rel in ("scripts", os.path.join("models", "presets")):
            olds.append(_swap_tree(root, repo, rel))
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return olds


def _restore_state(snap, bline_home, errors):
    for name in ("layout", "state", "copies.env", "settings.meta", "meta.json"):
        src = os.path.join(snap, name)
        if os.path.isfile(src):
            try:
                shutil.copy2(src, os.path.join(bline_home, name))
            except OSError as e:
                errors.append("could not restore %s: %s" % (name, e))


def _unsafe_dir(path, *forbidden):
    """True when path is too dangerous to delete (empty, root, or one of the forbidden trees)."""
    p = os.path.abspath(path or "")
    return p in ("", "/") or any(p == os.path.abspath(f) for f in forbidden if f)


def rollback(snap, bline_home, health_timeout=60, restart=None):
    """Restore everything create_snapshot recorded: code (git reset --hard on repos that were clean,
    file restore from the snapshot otherwise), layout/state/copies.env/settings.meta, and the engine
    binaries in the build dir; restarts the old stack when it was running and verifies /health.
    Never raises past its cleanup; returns {"ok", "healthy" (True/False/None), "errors"}.
    restart: whether the running stack may be stopped/started here - None follows the snapshot's
    was_running; False leaves a running stack untouched (the update failed before it stopped
    anything); True stops the new stack and brings the old one back."""
    res = {"ok": True, "healthy": None, "errors": []}
    meta = load_snapshot(snap)
    if meta is None:
        return {"ok": False, "healthy": None, "errors": ["snapshot %s has no readable meta.json" % snap]}
    if restart is None:
        restart = bool(meta.get("was_running"))
    repo, build_dir = meta.get("repo", ""), meta.get("build_dir", "")
    ctl = os.path.join(repo, "scripts", "bline-ctl.sh") if repo else ""
    env = dict(os.environ, BLINE_HOME=bline_home)

    def run_ctl(word, timeout):
        try:
            p = subprocess.run([ctl, word], env=env, capture_output=True, text=True, timeout=timeout)
            return p.returncode, (p.stdout + p.stderr).strip()
        except (OSError, subprocess.TimeoutExpired) as e:
            return 1, str(e)

    if meta.get("was_running") and restart:
        rc, out = run_ctl("stop", 180)
        if rc != 0:
            res["ok"] = False
            res["errors"].append("stopping the new stack failed: %s" % out)
    # code
    try:
        if meta.get("git") and meta.get("repo_clean", True) and meta.get("commit"):
            rc, out = git(repo, "reset", "--hard", meta["commit"])
            if rc != 0:
                res["ok"] = False
                res["errors"].append("git reset --hard %s failed: %s" % (meta["commit"][:12], out))
        elif os.path.isdir(os.path.join(snap, "repo")):
            for rel in ("scripts", os.path.join("models", "presets")):
                src = os.path.join(snap, "repo", *rel.split(os.sep))
                dst = os.path.join(repo, *rel.split(os.sep))
                if not os.path.isdir(src):
                    continue
                if os.path.isdir(dst):
                    shutil.rmtree(dst)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copytree(src, dst)
            for leftover in (os.path.join(repo, "scripts.old"), os.path.join(repo, "models", "presets.old")):
                if os.path.isdir(leftover):
                    shutil.rmtree(leftover)
    except OSError as e:
        res["ok"] = False
        res["errors"].append("restoring the code failed: %s" % e)
    # engine binaries: byte-identical restore of what the snapshot recorded
    try:
        for junk in (build_dir + ".new", build_dir + ".prev"):
            if os.path.isdir(junk):
                shutil.rmtree(junk)
        snap_build = os.path.join(snap, "build")
        if os.path.isdir(snap_build):
            if _unsafe_dir(build_dir, bline_home, repo):
                raise OSError("refusing to restore engine binaries into %s (not a build dir)" % build_dir)
            if os.path.isdir(build_dir):
                shutil.rmtree(build_dir)
            shutil.copytree(snap_build, build_dir)
    except OSError as e:
        res["ok"] = False
        res["errors"].append("restoring the engine binaries failed: %s" % e)
    _restore_state(snap, bline_home, res["errors"])
    if res["errors"]:
        res["ok"] = False
    if meta.get("was_running") and restart:
        rc, out = run_ctl("start", 120)
        if rc != 0:
            res["healthy"] = False
            res["errors"].append("restarting the old stack failed: %s" % out)
        else:
            lay = read_layout(os.path.join(bline_home, "layout"))
            host = lay.get("copy_host") or lay.get("host") or "127.0.0.1"
            host = "127.0.0.1" if host in ("0.0.0.0", "localhost", "") else host
            targets = [(host, c[2]) for c in lay["copies"]]
            front_h = lay.get("host", "127.0.0.1")
            front_h = "127.0.0.1" if front_h in ("0.0.0.0", "localhost", "") else front_h
            if lay.get("router_port"):
                targets.append((front_h, lay["router_port"]))
            elif lay.get("ui_port") and lay.get("ui_port") == lay.get("port"):
                targets.append((front_h, lay["ui_port"]))
            deadline = time.time() + health_timeout
            up = False
            while time.time() < deadline:
                up = all(_health_ok(h, p) for h, p in targets)
                if up:
                    break
                time.sleep(1)
            res["healthy"] = up
    return res


def _url_host(host):
    """An IPv6 host needs [brackets] inside a URL, or "http://::1:8123/health" is not a parseable URL."""
    host = host or ""
    return "[%s]" % host if (":" in host and not host.startswith("[")) else host


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every 3xx instead of following it: a redirect target is never this B-Line, and following one
    would carry the Authorization header to whatever server the redirect names."""

    def _refuse(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_302 = http_error_303 = http_error_307 = http_error_308 = _refuse


# No proxy (HTTP_PROXY/http_proxy/HTTPS_PROXY/https_proxy are ignored) and no redirects: the smoke
# test's Bearer key must never reach a proxy or a redirect target (same pattern as bline-doctor.py).
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def _health_ok(host, port, timeout=3):
    try:
        with _NO_PROXY_OPENER.open("http://%s:%s/health" % (_url_host(host), port), timeout=timeout) as r:
            return r.status == 200
    except (OSError, urllib.error.URLError, http.client.HTTPException):
        return False


# ---- part 3: engine staging, swap, smoke test, prune, the cmd_update orchestrator ---------------------------------
def _http(method, url, headers=None, body=None, timeout=30):
    """(status, body-bytes); an HTTP error status is returned as its code, a connection failure raises OSError.
    Goes through _NO_PROXY_OPENER: HTTP_PROXY is ignored and a 3xx is reported, never followed."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {"Content-Type": "application/json"})
    try:
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            err_body = e.read()
        except (OSError, http.client.HTTPException):
            err_body = b""
        try:
            e.close()
        except Exception:
            pass
        return e.code, err_body


LAYOUT_ENV_MAP = (
    ("neo_dir", "NEO_DIR"),
    ("ze_loader", "ZE_LOADER_DIR"),
    ("xen_oneapi", "XEN_ONEAPI"),
    ("xen_dnnl_root", "XEN_DNNL_ROOT"),
)
NINJA_PROGRESS_RE = re.compile(r"^\s*\[(\d+)/(\d+)\]\s*(.*)")


def _layout_env(layout=None, base=None):
    """Build a child environment carrying layout's NEO_DIR / ZE_LOADER_DIR / XEN_ONEAPI / XEN_DNNL_ROOT."""
    env = dict(os.environ if base is None else base)
    if isinstance(layout, dict):
        for key, var in LAYOUT_ENV_MAP:
            val = str(layout.get(key) or "").strip()
            if val:
                env[var] = val
    return env


def _run_build_streaming(cmd, cwd, env, log_path=None):
    """Run build.sh while teeing every line to log_path and emitting periodic progress lines."""
    tail = collections.deque(maxlen=40)
    log_fh = None
    if log_path:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        log_fh = open(log_path, "w", encoding="utf-8", errors="replace")
    try:
        try:
            step_secs = float(os.environ.get("BLINE_BUILD_PROGRESS_SECS") or "5")
        except ValueError:
            step_secs = 5.0
        heartbeat_secs = max(step_secs, 30.0) if "BLINE_BUILD_PROGRESS_SECS" not in os.environ else step_secs
        t0 = time.monotonic()
        last_emit = t0
        last_pct = -10
        seen_ninja = False
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace", bufsize=1)
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                if log_fh is not None:
                    log_fh.write(raw)
                    log_fh.flush()
                line = raw.strip()
                if not line:
                    continue
                tail.append(line)
                now = time.monotonic()
                m = NINJA_PROGRESS_RE.match(line)
                if m:
                    done, total = int(m.group(1)), int(m.group(2))
                    pct = (100 * done // total) if total > 0 else 0
                    desc = m.group(3).strip()
                    if len(desc) > 60:
                        desc = desc[:57] + "..."
                    if not seen_ninja or done >= total or pct - last_pct >= 10 or (now - last_emit) >= step_secs:
                        suffix = (": " + desc) if desc else ""
                        emit("info", "[build] %d/%d targets (%d%%)%s" % (done, total, pct, suffix))
                        seen_ninja = True
                        last_emit = now
                        last_pct = pct
                elif "-- Configuring done" in line or "-- Generating done" in line or "tests passed" in line or "tests failed" in line:
                    emit("info", "[build] %s" % line[:120])
                    last_emit = now
                elif (now - last_emit) >= heartbeat_secs:
                    emit("info", "[build] still building (%ds): %s" % (int(now - t0), line[:80]))
                    last_emit = now
        finally:
            rc = proc.wait()
        return rc, list(tail)
    finally:
        if log_fh is not None:
            log_fh.close()


def stage_new_engine(repo, scripts_dir, build_dir, build_from_source=False, layout=None, bline_home=None):
    """Stage the new engine into build_dir.new BEFORE anything running is stopped: bline-engine-fetch.py
    (item 1) when it is installed and compatible, else a source build with BUILD=build_dir.new. Layout's
    NEO_DIR, ZE_LOADER_DIR, XEN_ONEAPI and XEN_DNNL_ROOT are forwarded to both check-compat and build.sh,
    and build.sh output is teed to $BLINE_HOME/logs/update-build.log with periodic progress lines. On any
    failure the staged dir is removed and UpdateError is raised; running servers are never touched."""
    staged = build_dir + ".new"
    if os.path.isdir(staged):
        shutil.rmtree(staged)
    child_env = _layout_env(layout)
    if bline_home:
        child_env["BLINE_HOME"] = bline_home
    fetch = os.path.join(repo, "scripts", "bline-engine-fetch.py")
    staged_ok = False
    if not build_from_source and os.path.isfile(fetch):
        try:
            cc_cmd = [sys.executable, "-I", fetch, "check-compat", "--repo", repo]
            if child_env.get("NEO_DIR"):
                cc_cmd += ["--neo-dir", child_env["NEO_DIR"]]
            rc = subprocess.run(cc_cmd, env=child_env, capture_output=True).returncode
            if rc == 0:
                f_cmd = [sys.executable, "-I", fetch, "fetch", "--dest-build", staged]
                if bline_home:
                    f_cmd += ["--cache-dir", os.path.join(bline_home, "cache")]
                rc = subprocess.run(f_cmd, env=child_env, capture_output=True, text=True).returncode
                staged_ok = rc == 0 and os.path.isdir(staged) and snapshot_engine_files(staged)
            if not staged_ok:
                emit("info", "the prebuilt engine is not usable here; building from source instead")
        except OSError:
            emit("info", "bline-engine-fetch.py could not run; building from source instead")
    if not staged_ok:
        build = os.path.join(scripts_dir, "b70", "build.sh")
        if not os.path.isfile(build):
            shutil.rmtree(staged, ignore_errors=True)
            raise UpdateError("no way to obtain the new engine: %s/b70/build.sh is missing and "
                              "bline-engine-fetch.py is not installed" % scripts_dir, EXIT_FAILED)
        env = dict(child_env, BUILD=staged)
        log_path = os.path.join(bline_home, "logs", "update-build.log") if bline_home else None
        emit("info", "building the new engine from source (log: %s)" % log_path if log_path else "building the new engine from source")
        rc, tail = _run_build_streaming([build, "--test"], repo, env, log_path=log_path)
        if rc != 0:
            shutil.rmtree(staged, ignore_errors=True)
            log_note = ("; full log: " + log_path) if log_path else ""
            raise UpdateError("building the new engine failed (the running servers were not touched%s): %s"
                              % (log_note, tail[-1:] if tail else []), EXIT_FAILED)
        if not snapshot_engine_files(staged):
            shutil.rmtree(staged, ignore_errors=True)
            raise UpdateError("the build produced no engine files in %s (the running servers were not touched)"
                              % staged, EXIT_FAILED)
    return staged


def swap_build_dir(repo, build_dir, staged, bline_home, was_running):
    """Stop the stack, atomically swap build_dir <-> staged, start it again. Returns the old dir
    (build_dir.prev). A failed stop (BLINE_STOP_KILL=0) or start raises UpdateError; the caller rolls back."""
    ctl = os.path.join(repo, "scripts", "bline-ctl.sh")
    env = dict(os.environ, BLINE_HOME=bline_home)
    if was_running:
        p = subprocess.run([ctl, "stop"], env=env, capture_output=True, text=True, timeout=300)
        if p.returncode != 0:
            raise UpdateError("stopping the running stack failed (BLINE_STOP_KILL=0?); the update aborts "
                              "and rolls the code back: %s" % (p.stdout + p.stderr).strip(), EXIT_FAILED)
    old = build_dir + ".prev"
    if os.path.isdir(old):
        shutil.rmtree(old)
    had = os.path.isdir(build_dir)
    if had:
        os.rename(build_dir, old)
    try:
        os.rename(staged, build_dir)
    except OSError:
        if had:
            os.rename(old, build_dir)
        e = UpdateError("swapping the build dir failed", EXIT_FAILED)
        e.stopped = bool(was_running)          # the old stack is down: rollback must bring it back
        raise e
    if was_running:
        p = subprocess.run([ctl, "start"], env=env, capture_output=True, text=True, timeout=300)
        if p.returncode != 0:
            e = UpdateError("starting the new stack failed: %s" % (p.stdout + p.stderr).strip(), EXIT_FAILED)
            e.stopped = True
            raise e
    return old


def run_smoke_test(lay, bline_home, timeout_s=None):
    """The live smoke test: wait for every copy's (and the router's) /health, ask one question with the
    key from the key file (read into memory only, never printed, never an argument), assert HTTP 200 with
    a non-empty answer, and assert an unauthenticated /v1/models gets 401. Raises UpdateError with a
    plain reason that never contains the key."""
    timeout_s = int(timeout_s if timeout_s is not None else os.environ.get("BLINE_WAIT", "900"))
    copies = lay.get("copies", [])
    if not copies:
        raise UpdateError("the layout names no copies to smoke-test", EXIT_FAILED)
    front = lay.get("host", "127.0.0.1")
    front = "127.0.0.1" if front in ("0.0.0.0", "localhost", "") else front
    copy_host = lay.get("copy_host") or front
    copy_host = "127.0.0.1" if copy_host in ("0.0.0.0", "localhost", "") else copy_host
    router = lay.get("router_port")
    ui_front = lay.get("ui_port") if (not router and lay.get("ui_port") and lay.get("ui_port") == lay.get("port")) else None
    front_port = router or ui_front
    base = "http://%s:%s" % (_url_host(front if front_port else copy_host), front_port or copies[0][2])
    targets = [(copy_host, c[2]) for c in copies] + ([(front, front_port)] if front_port else [])
    pending, deadline = list(targets), time.time() + timeout_s
    while pending and time.time() < deadline:
        pending = [t for t in pending if not _health_ok(t[0], t[1])]
        if pending:
            time.sleep(1)
    if pending:
        raise UpdateError("the servers did not answer /health in time (port %s); see %s/logs"
                          % (",".join(str(t[1]) for t in pending), bline_home), EXIT_FAILED)
    keyfile = lay.get("keyfile", "")
    try:
        with open(keyfile) as f:
            key = f.read().strip()
    except OSError:
        raise UpdateError("the API key file %s cannot be read" % keyfile, EXIT_FAILED)
    if not key:
        raise UpdateError("the API key file %s is empty" % keyfile, EXIT_FAILED)
    auth = {"Authorization": "Bearer " + key}
    try:
        code, body = _http("GET", base + "/v1/models", headers=auth)
        model = json.loads(body)["data"][0]["id"] if code == 200 else None
        if not model:
            raise UpdateError("the served model list could not be read (HTTP %s)" % code, EXIT_FAILED)
        q = json.dumps({"model": model, "messages": [{"role": "user", "content": "Say hello in five words."}],
                        "max_tokens": 32, "chat_template_kwargs": {"enable_thinking": False}}).encode()
        code, body = _http("POST", base + "/v1/chat/completions", headers=auth, body=q, timeout=180)
        if code != 200:
            raise UpdateError("the test question got HTTP %s (expected 200)" % code, EXIT_FAILED)
        answer = json.loads(body).get("choices", [{}])[0].get("message", {}).get("content", "")
        if not str(answer).strip():
            raise UpdateError("the test question got HTTP 200 but no answer text", EXIT_FAILED)
        code, _ = _http("GET", base + "/v1/models", timeout=30)
        if code != 401:
            raise UpdateError("a request without the key got HTTP %s (expected 401)" % code, EXIT_FAILED)
    except UpdateError:
        raise
    except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError) as e:
        raise UpdateError("the smoke test could not complete: %s" % e, EXIT_FAILED)
    emit("ok", "smoke test: the model answered (%d chars); no key -> refused (401)" % len(str(answer)))


def prune_backups(bline_home, keep=3):
    """Remove backups/update-* and backups/settings-* beyond the newest keep, never the snapshot named
    in backups/last-successful-update. Returns the removed names."""
    bdir = os.path.join(bline_home, "backups")
    if not os.path.isdir(bdir):
        return []
    protected = ""
    try:
        with open(os.path.join(bdir, "last-successful-update")) as f:
            protected = f.read().strip()
    except OSError:
        pass
    removed = []
    for prefix in UPDATE_DIRS:
        dirs = sorted(d for d in os.listdir(bdir) if d.startswith(prefix) and os.path.isdir(os.path.join(bdir, d)))
        old = dirs if keep <= 0 else dirs[:-keep]
        for d in old:
            if d == protected:
                continue
            shutil.rmtree(os.path.join(bdir, d), ignore_errors=True)
            removed.append(d)
    return removed


def cmd_update(opts):
    """The transactional update: args -> lock -> disk -> repo-clean -> (check/dry-run report) ->
    snapshot -> apply -> stage engine -> swap -> smoke test; any failure after the snapshot rolls back.
    Returns the exit code: 0 ok/up-to-date/check/dry-run/--no-restart; 1 failed, rolled back cleanly;
    2 preflight refusal (nothing changed); 3 rolled back but the old stack is not healthy; 4 rollback
    itself errored. The API key is never printed, logged or snapshotted."""
    bhome = os.path.realpath(opts.get("bline_home") or os.path.expanduser("~/.local/share/bline"))
    layout_path = os.path.join(bhome, "layout")
    lay = read_layout(layout_path)
    repo_arg = opts.get("repo") or lay.get("repo") or ""
    repo = os.path.realpath(repo_arg) if repo_arg else ""
    if not repo or not os.path.isdir(repo):
        raise UpdateError("no repository to update: %s names no repo= and none was given" % layout_path,
                          EXIT_PREFLIGHT)
    build_dir = os.path.realpath(lay.get("build") or os.environ.get("BLINE_BUILD") or os.path.join(repo, "build"))
    scripts_dir = lay.get("scripts") or os.path.join(repo, "scripts")
    tarball = opts.get("from_tarball") or ""
    keep = int(opts.get("keep_backups", 3) or 3)
    if tarball and opts.get("build_from_source"):
        raise UpdateError("--from-tarball and --build-from-source exclude each other", EXIT_PREFLIGHT)
    if tarball and re.match(r"^https?://", tarball) and not opts.get("tarball_sha256"):
        raise UpdateError("--tarball-sha256=HEX is required for a URL tarball; re-run with the pinned checksum",
                          EXIT_PREFLIGHT)

    lock_fd = acquire_update_lock(bhome)          # 1. lock (held for the whole run)
    try:
        running = was_running(bhome)
        if opts.get("check"):                     # 2a. --check: report, change nothing
            if tarball:
                emit("plan", "would apply the tarball %s (sha256 %s)" % (tarball, opts.get("tarball_sha256") or "not given"))
                return EXIT_OK
            remote, branch = git_update_target(repo)
            rc, _o, err = git_full(repo, "fetch", remote, branch)
            if rc != 0:
                raise UpdateError("git fetch %s %s failed: %s" % (remote, branch, err), EXIT_FAILED)
            ahead = git_ahead(repo) or 0
            if not ahead:
                emit("ok", "already up to date (%s)" % current_version(repo)[:12])
            else:
                emit("plan", "%d new commit(s) on %s/%s: %s..%s" % (ahead, remote, branch,
                             current_version(repo)[:12], git(repo, "rev-parse", "FETCH_HEAD")[1][:12]))
            return EXIT_OK

        # 2b. preflight: disk, then repo-clean, then the confirmation
        snap_bytes = dir_bytes(build_dir) + dir_bytes(os.path.join(repo, "scripts")) \
            + dir_bytes(os.path.join(repo, "models", "presets"))
        need = snap_bytes * 2.0 / GIB + 2         # snapshot + the staged engine + 2 GiB spare
        ok, msg = check_free_disk(bhome, need, "snapshot ~%.1f GiB + staged engine ~%.1f GiB"
                                  % (snap_bytes / GIB, snap_bytes / GIB))
        if not ok:
            raise UpdateError(msg, EXIT_PREFLIGHT)
        if is_git_repo(repo):
            clean, msg = check_repo_clean(repo)
            if not clean:
                raise UpdateError(msg, EXIT_PREFLIGHT)
        if not opts.get("yes") and not opts.get("dry_run") and not opts.get("check"):
            if not sys.stdin.isatty():
                raise UpdateError("this update needs a confirmation; re-run with --yes", EXIT_PREFLIGHT)
            if input("apply the update to %s and restart the servers? [y/N] " % repo).strip().lower() not in ("y", "yes"):
                emit("info", "not applied")
                return EXIT_OK
        if opts.get("dry_run"):                   # 2c. --dry-run: report, change nothing
            if tarball:
                emit("plan", "would verify the tarball %s, swap scripts/ and models/presets/, stage the engine, "
                             "swap the build dir, restart and smoke-test" % tarball)
            else:
                remote, branch = git_update_target(repo)
                rc, _o, err = git_full(repo, "fetch", remote, branch)
                if rc != 0:
                    raise UpdateError("git fetch %s %s failed: %s" % (remote, branch, err), EXIT_FAILED)
                ahead = git_ahead(repo) or 0
                tip = git(repo, "rev-parse", "FETCH_HEAD")[1][:12]
                what = ("%d new commit(s): %s..%s" % (ahead, current_version(repo)[:12], tip)) if ahead \
                    else "already up to date (%s)" % current_version(repo)[:12]
                emit("plan", "would fetch %s/%s, %s, stage the engine%s, swap the build dir, restart and "
                             "smoke-test (backup: %s/backups/update-<stamp>)"
                             % (remote, branch, what, " from source" if opts.get("build_from_source") else "", bhome))
            emit("ok", "dry run: nothing was changed")
            return EXIT_OK

        # 3. fetch + up-to-date (before the snapshot: an up-to-date run changes nothing at all)
        olds = []
        if tarball:
            src = fetch_tarball(tarball, os.path.join(bhome, "run", "update-dl"))
        else:
            remote, branch = git_update_target(repo)
            rc, _o, err = git_full(repo, "fetch", remote, branch)
            if rc != 0:
                raise UpdateError("git fetch %s %s failed: %s" % (remote, branch, err), EXIT_FAILED)
            ahead = git_ahead(repo)
            if ahead is None:
                raise UpdateError("could not determine how far %s/%s is ahead" % (remote, branch), EXIT_FAILED)
            if not ahead:
                emit("ok", "already up to date (%s); nothing restarted" % current_version(repo)[:12])
                return EXIT_OK

        # 4. snapshot: the first real mutation
        snap, meta = create_snapshot(bhome, repo, build_dir, layout_path, running)
        emit("info", "snapshot: %s" % snap)
        applied = False
        swapping = False
        try:
            # 5. apply the new code
            if tarball:
                olds = apply_tarball_update(src, repo, opts.get("tarball_sha256"))
            else:
                apply_git_update(repo, remote, branch, do_fetch=False)
            applied = True
            if opts.get("no_restart"):
                # 6a. --no-restart: stage + swap the binaries, leave the running servers alone
                staged = stage_new_engine(repo, scripts_dir, build_dir, opts.get("build_from_source"),
                                          layout=lay, bline_home=bhome)
                if os.path.isdir(build_dir + ".prev"):
                    shutil.rmtree(build_dir + ".prev")
                if os.path.isdir(build_dir):
                    os.rename(build_dir, build_dir + ".prev")
                os.rename(staged, build_dir)
                for o in olds:
                    shutil.rmtree(o, ignore_errors=True)
                emit("info", "run 'scripts/bline-ctl.sh restart' to activate")
                _finish_success(bhome, snap, keep)
                return EXIT_OK
            # 6. stage the new engine before stopping anything
            staged = stage_new_engine(repo, scripts_dir, build_dir, opts.get("build_from_source"),
                                      layout=lay, bline_home=bhome)
            # 7. swap: stop -> rename -> start
            swapping = True                    # from here the stack may be stopped
            swap_build_dir(repo, build_dir, staged, bhome, running)
            # 8. the live smoke test
            try:
                run_smoke_test(lay, bhome)
            except UpdateError as e:
                e.stopped = True               # the new stack runs; rollback must bring the old one back
                raise
        except (UpdateError, OSError, subprocess.TimeoutExpired, Exception) as e:
            # Any failure after the snapshot rolls back, not only UpdateError: an OSError (rename,
            # disk) or a TimeoutExpired (stop/start) must not leave new code with stopped servers.
            if not isinstance(e, UpdateError):
                err = UpdateError("unexpected %s: %s" % (type(e).__name__, e), EXIT_FAILED)
                err.stopped = swapping
                e = err
            # 9. anything from here on rolls back; the exit code follows the spec's table.
            # restart only when the swap actually stopped the stack (e.stopped): a failure before
            # the swap leaves the running servers untouched, as the spec requires.
            res = rollback(snap, bhome, restart=getattr(e, "stopped", False))
            for o in olds:
                shutil.rmtree(o, ignore_errors=True)
            if e.code == EXIT_PREFLIGHT:
                emit("STOP", "%s (nothing in the tree changed)" % e)
                return EXIT_PREFLIGHT
            if not res["ok"]:
                emit("STOP", "the update failed (%s) and the rollback hit errors: %s" % (e, "; ".join(res["errors"])))
                emit("STOP", "manual recovery: your files are in %s (meta.json says what to restore); "
                             "copy them back, then run scripts/bline-ctl.sh status" % snap)
                return EXIT_ROLLBACK_ERROR
            if running and res["healthy"] is False:
                emit("STOP", "the update failed (%s) and the old stack did not come back healthy; "
                             "the backup is %s" % (e, snap))
                emit("STOP", "manual recovery: stop with scripts/bline-ctl.sh stop, inspect %s/logs, "
                             "restore from the backup, then start again" % snap)
                return EXIT_UNHEALTHY
            emit("STOP", "the update failed (%s); rolled back cleanly, %s"
                 % (e, "the old stack is running again" if running else "nothing was running before"))
            return EXIT_FAILED
        # 10. success: marker, prune, clean up the replaced trees
        for o in olds:
            shutil.rmtree(o, ignore_errors=True)
        _finish_success(bhome, snap, keep)
        if tarball:
            emit("ok", "updated from the tarball %s (sha256 %s); the smoke test passed"
                 % (os.path.basename(tarball), (opts.get("tarball_sha256") or "unverified")[:12]))
        else:
            emit("ok", "updated to %s; the smoke test passed" % current_version(repo)[:12])
        return EXIT_OK
    finally:
        try:
            os.close(lock_fd)
        except OSError:
            pass


def _finish_success(bhome, snap, keep):
    """Record the successful update and prune old backups (never the recorded one)."""
    bdir = os.path.join(bhome, "backups")
    os.makedirs(bdir, exist_ok=True)
    with open(os.path.join(bdir, "last-successful-update"), "w") as f:
        f.write(os.path.basename(snap) + "\n")
    prune_backups(bhome, keep)
