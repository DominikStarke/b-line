#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
# Tests for the update primitives in scripts/bline_update_lib.py. Host only: no GPU, no network, no sudo.
#   PYTHONDONTWRITEBYTECODE=1 python3 -I tests/install/test-update-core.py [WORKDIR]
# Section 1: version, repo-clean, disk preflight, lock, snapshot. Section 2: git/tarball/rollback.
# Section 3: engine staging, smoke test primitives.
import hashlib, importlib.util, json, os, shutil, subprocess, sys, tarfile, tempfile, time

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
spec = importlib.util.spec_from_file_location("bline_update_lib", os.path.join(REPO, "scripts", "bline_update_lib.py"))
LIB = importlib.util.module_from_spec(spec)
spec.loader.exec_module(LIB)

WORK = os.path.realpath(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="ux4-core-"))
os.makedirs(WORK, exist_ok=True)
PASS = FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS  %s" % name)
    else:
        FAIL += 1
        print("FAIL  %s" % name)


# Fixed commit dates: the fake repositories do not depend on the second the test runs in (the same seed content and
# message gives the same commit id in every fake repository, whatever the clock says).
for _k in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
    os.environ[_k] = "2026-01-01T00:00:00+0000"


def sh(*args, **kw):
    return subprocess.run(args, capture_output=True, text=True, **kw)


def mkgit(path, files):
    """A git repository at path with the given {relpath: content} committed."""
    os.makedirs(path, exist_ok=True)
    for rel, content in files.items():
        fp = os.path.join(path, rel)
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        with open(fp, "w") as f:
            f.write(content)
    sh("git", "-C", path, "init", "-q")
    sh("git", "-C", path, "config", "user.email", "t@t")
    sh("git", "-C", path, "config", "user.name", "t")
    sh("git", "-C", path, "add", "-A")
    sh("git", "-C", path, "commit", "-qm", "seed")
    return path


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


print("== section 1: version, repo-clean, disk preflight, lock, snapshot")

# current_version: git HEAD, else VERSION file, else BLINE_BAKED_REV
g1 = mkgit(os.path.join(WORK, "g1"), {"a.txt": "x"})
head = sh("git", "-C", g1, "rev-parse", "HEAD").stdout.strip()
check("current_version: git HEAD sha when .git exists", LIB.current_version(g1) == head)
n1 = os.path.join(WORK, "nogit")
os.makedirs(n1)
open(os.path.join(n1, "VERSION"), "w").write("v9.9.9-bline\n")
check("current_version: VERSION file without .git", LIB.current_version(n1) == "v9.9.9-bline")
os.makedirs(os.path.join(WORK, "empty-nogit"), exist_ok=True)
os.environ["BLINE_BAKED_REV"] = "deadbeef"
check("current_version: BLINE_BAKED_REV fallback without .git or VERSION", LIB.current_version(os.path.join(WORK, "empty-nogit")) == "deadbeef")

# check_repo_clean: clean passes, a dirty tracked file is refused with the exact message
clean, msg = LIB.check_repo_clean(g1)
check("check_repo_clean: clean repo passes", clean and msg == "")
with open(os.path.join(g1, "a.txt"), "w") as f:
    f.write("changed")
clean, msg = LIB.check_repo_clean(g1)
check("check_repo_clean: dirty tracked file refused with the exact message",
      not clean and msg == "uncommitted changes in %s; commit or stash them before updating" % g1)
sh("git", "-C", g1, "checkout", "-q", "--", "a.txt")

# check_free_disk: names every number; BLINE_FAKE_DISK_GB is the test hook
os.environ["BLINE_FAKE_DISK_GB"] = "3"
check("free_gib: BLINE_FAKE_DISK_GB hook", LIB.free_gib(WORK) == 3.0)
ok, msg = LIB.check_free_disk(WORK, 10, "snapshot ~1 GiB + staged engine ~7 GiB")
check("check_free_disk: refuses with the numbers named",
      not ok and "3.0 GiB free" in msg and "10.0 GiB" in msg and "2 GiB spare" in msg)
ok, _ = LIB.check_free_disk(WORK, 2, "x")
check("check_free_disk: enough room passes", ok)
del os.environ["BLINE_FAKE_DISK_GB"]

# lock: contention exits 2 naming the holder; a leftover lock file is reclaimed
home = os.path.join(WORK, "home1")
fd = LIB.acquire_update_lock(home)
try:
    LIB.acquire_update_lock(home)
    check("lock: second holder refused", False)
except LIB.UpdateError as e:
    check("lock: second holder refused with exit code 2 and the holder PID",
          e.code == LIB.EXIT_PREFLIGHT and str(os.getpid()) in str(e))
os.close(fd)
fd2 = LIB.acquire_update_lock(home)
check("lock: released lock can be taken again", fd2 is not None)
os.close(fd2)
with open(os.path.join(home, "run", "update.lock"), "w") as f:
    f.write("999999999\n")   # a dead holder: flock semantics must reclaim it
fd = LIB.acquire_update_lock(home)
check("lock: leftover lock file with a dead PID is reclaimed", fd is not None)
os.close(fd)

# snapshot: engine files byte-identical, strays left out, state copied, meta recorded
repo = mkgit(os.path.join(WORK, "snaprepo"), {"VERSION": "v1\n", "models/presets/demo.env": "XEN_DEMO=1\n"})
bd = os.path.join(WORK, "build")
os.makedirs(bd)
for name, content in (("xenithium-server", "ENGINE-V1"), ("xenithium-probe", "PROBE-V1"),
                      ("libxenithium_kernels_xl.so", "LIB-V1"), (".bline-prebuilt.json", "{}"),
                      ("junk.o", "not an engine file")):
    open(os.path.join(bd, name), "w").write(content)
for name in ("layout", "state", "copies.env", "settings.meta"):
    open(os.path.join(home, name), "w").write("old %s\n" % name)
snap, meta = LIB.create_snapshot(home, repo, bd, os.path.join(home, "layout"), True)
check("snapshot: created under backups/update-<stamp>", os.path.basename(snap).startswith("update-") and os.path.isdir(snap))
check("snapshot: engine files copied byte-identically",
      all(sha(os.path.join(snap, "build", n)) == sha(os.path.join(bd, n))
          for n in ("xenithium-server", "xenithium-probe", "libxenithium_kernels_xl.so", ".bline-prebuilt.json")))
check("snapshot: non-engine files left out", not os.path.exists(os.path.join(snap, "build", "junk.o")))
check("snapshot: state files copied", all(os.path.isfile(os.path.join(snap, n)) for n in ("layout", "state", "copies.env", "settings.meta")))
check("snapshot: meta.json records commit, repo and was_running",
      LIB.load_snapshot(snap)["commit"] == LIB.current_version(repo)
      and LIB.load_snapshot(snap)["was_running"] is True
      and LIB.load_snapshot(snap)["repo"] == repo)
# a tarball install (no .git): the code itself is snapshotted
tg = os.path.join(WORK, "tarball-src")
os.makedirs(tg)
for rel, content in (("scripts/b70/build.sh", "#!/bin/sh\n"), ("models/presets/demo.env", "XEN_DEMO=1\n")):
    fp = os.path.join(tg, rel)
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    open(fp, "w").write(content)
snap2, meta2 = LIB.create_snapshot(home, tg, bd, os.path.join(home, "layout"), False)
check("snapshot: tarball install snapshots scripts/ and models/presets/",
      not meta2["git"] and os.path.isfile(os.path.join(snap2, "repo", "scripts", "b70", "build.sh"))
      and os.path.isfile(os.path.join(snap2, "repo", "models", "presets", "demo.env")))
check("was_running: False without a tagged supervisor pid", LIB.was_running(home) is False)

print("== section 2: git fast-forward, tarball safety, rollback")


def io_bytes(b):
    import io
    return io.BytesIO(b)


def mkremote(name, files):
    """A bare 'origin' plus a working clone of it (real git, local file transport, no network)."""
    seed = mkgit(os.path.join(WORK, name + "-seed"), files)
    bare = os.path.join(WORK, name + ".git")
    sh("git", "clone", "-q", "--bare", seed, bare)
    clone = os.path.join(WORK, name + "-clone")
    sh("git", "clone", "-q", bare, clone)
    sh("git", "-C", clone, "config", "user.email", "t@t")
    sh("git", "-C", clone, "config", "user.name", "t")
    return bare, clone


def head_of(path):
    return sh("git", "-C", path, "rev-parse", "HEAD").stdout.strip()


V1 = {"VERSION": "v1\n", "scripts/b70/build.sh": "#!/bin/sh\necho v1\n", "models/presets/demo.env": "XEN_DEMO=1\n"}
bare, clone = mkremote("ff", V1)
# a second clone that has not seen v2 yet: it must fast-forward once v2 is pushed
clone2 = os.path.join(WORK, "ff-late")
sh("git", "clone", "-q", bare, clone2)
sh("git", "-C", clone2, "config", "user.email", "t@t")
sh("git", "-C", clone2, "config", "user.name", "t")
# push v2 to the bare origin, then fast-forward clone2
with open(os.path.join(clone, "VERSION"), "w") as f:
    f.write("v2\n")
sh("git", "-C", clone, "add", "-A")
sh("git", "-C", clone, "commit", "-qm", "v2")
sh("git", "-C", clone, "push", "-q", "origin", "HEAD")
v2sha = head_of(clone)
LIB.apply_git_update(clone2)
check("apply_git_update: fast-forward pull succeeds and the tree is v2",
      head_of(clone2) == v2sha and open(os.path.join(clone2, "VERSION")).read() == "v2\n")
check("git_ahead: zero when up to date", LIB.git_ahead(clone2) == 0)

# diverged history: a refusal (exit 2), the local tree untouched
bare_d, cloneD = mkremote("div", V1)
with open(os.path.join(cloneD, "VERSION"), "w") as f:
    f.write("remote-v2\n")
sh("git", "-C", cloneD, "commit", "-aqm", "remote v2")
sh("git", "-C", cloneD, "push", "-q", "origin", "HEAD")
cloneB = os.path.join(WORK, "div-cloneB")
sh("git", "clone", "-q", bare_d, cloneB)
sh("git", "-C", cloneB, "config", "user.email", "t@t")
sh("git", "-C", cloneB, "config", "user.name", "t")
with open(os.path.join(cloneB, "VERSION"), "w") as f:
    f.write("local-v2\n")
sh("git", "-C", cloneB, "commit", "-aqm", "local v2")
localb = head_of(cloneB)
try:
    LIB.apply_git_update(cloneB)
    check("apply_git_update: diverged history refused", False)
except LIB.UpdateError as e:
    check("apply_git_update: diverged history refused with exit 2", e.code == LIB.EXIT_PREFLIGHT)
check("apply_git_update: diverged refusal leaves the tree unchanged",
      head_of(cloneB) == localb and open(os.path.join(cloneB, "VERSION")).read() == "local-v2\n")

# an unreachable remote is a plain failure
os.environ["BLINE_UPDATE_REMOTE"] = "no-such-remote"
try:
    LIB.apply_git_update(cloneB)
    check("apply_git_update: bad remote fails with a message", False)
except LIB.UpdateError as e:
    check("apply_git_update: bad remote fails with a message", "git fetch" in str(e))
del os.environ["BLINE_UPDATE_REMOTE"]

# tarball: a good one swaps scripts/ and models/presets/ atomically; the old trees are kept as .old
tar_src = mkgit(os.path.join(WORK, "tar-src"),
                {"VERSION": "v2\n", "scripts/b70/build.sh": "#!/bin/sh\necho v2\n", "models/presets/demo.env": "XEN_DEMO=1-v2\n"})
sh("git", "-C", tar_src, "archive", "--format=tar", "--prefix=bline-2.0/", "HEAD", "-o", os.path.join(WORK, "rel.tar"))
good_sha = sha(os.path.join(WORK, "rel.tar"))
bare_t, clone_t = mkremote("tar", V1)
olds = LIB.apply_tarball_update(os.path.join(WORK, "rel.tar"), clone_t, good_sha)
check("apply_tarball_update: verified tarball swaps scripts/ and models/presets/",
      open(os.path.join(clone_t, "scripts", "b70", "build.sh")).read() == "#!/bin/sh\necho v2\n"
      and open(os.path.join(clone_t, "models", "presets", "demo.env")).read() == "XEN_DEMO=1-v2\n"
      and os.path.isdir(os.path.join(clone_t, "scripts.old")))
# wrong sha, missing sha for a URL, and local-without-sha (warns, then works)
before = open(os.path.join(clone_t, "scripts", "b70", "build.sh")).read()
try:
    LIB.apply_tarball_update(os.path.join(WORK, "rel.tar"), clone_t, "0" * 64)
    check("apply_tarball_update: wrong sha256 refused", False)
except LIB.UpdateError as e:
    check("apply_tarball_update: wrong sha256 refused with exit 2", e.code == LIB.EXIT_PREFLIGHT)
check("apply_tarball_update: refusal changed nothing", open(os.path.join(clone_t, "scripts", "b70", "build.sh")).read() == before)
try:
    LIB.apply_tarball_update("https://example.invalid/rel.tar", clone_t, None)
    check("apply_tarball_update: URL without --tarball-sha256 refused", False)
except LIB.UpdateError as e:
    check("apply_tarball_update: URL without --tarball-sha256 refused with exit 2", e.code == LIB.EXIT_PREFLIGHT)
LIB.apply_tarball_update(os.path.join(WORK, "rel.tar"), clone_t, None)
check("apply_tarball_update: local tarball without sha warns but proceeds",
      open(os.path.join(clone_t, "scripts", "b70", "build.sh")).read() == "#!/bin/sh\necho v2\n")

# malicious members are refused before anything is extracted
def mk_bad_tar(path, kind):
    with tarfile.open(path, "w") as t:
        if kind == "traversal":
            ti = tarfile.TarInfo("../escape"); ti.size = 2
            t.addfile(ti, io_bytes(b"x\n"))
        elif kind == "symlink":
            ti = tarfile.TarInfo("link"); ti.type = tarfile.SYMTYPE; ti.linkname = "/etc/passwd"
            t.addfile(ti)
        else:
            ti = tarfile.TarInfo("/etc/evil"); ti.size = 1
            t.addfile(ti, io_bytes(b"x"))


for kind in ("traversal", "symlink", "absolute"):
    bad = os.path.join(WORK, "bad-%s.tar" % kind)
    mk_bad_tar(bad, kind)
    try:
        LIB.apply_tarball_update(bad, clone_t, None)
        check("safe_extract_tar: %s member refused" % kind, False)
    except LIB.UpdateError as e:
        check("safe_extract_tar: %s member refused" % kind, e.code == LIB.EXIT_PREFLIGHT)

# rollback on a git repo: HEAD, binaries and state come back byte-identically
rrepo = mkgit(os.path.join(WORK, "rbrepo"), {"VERSION": "v1\n", "scripts/b70/build.sh": "#!/bin/sh\n"})
rhome = os.path.join(WORK, "rbhome")
os.makedirs(os.path.join(rhome, "run"), exist_ok=True)
rbd = os.path.join(WORK, "rbbuild")
os.makedirs(rbd)
open(os.path.join(rbd, "xenithium-server"), "w").write("ENGINE-V1")
open(os.path.join(rhome, "copies.env"), "w").write("XEN_DEMO=1\n")
open(os.path.join(rhome, "layout"), "w").write("repo=%s\n" % rrepo)
snap, _ = LIB.create_snapshot(rhome, rrepo, rbd, os.path.join(rhome, "layout"), False)
bin_sha = sha(os.path.join(rbd, "xenithium-server"))
rrepo_v1 = head_of(rrepo)
# the "update": new commit, new binaries, changed state
with open(os.path.join(rrepo, "VERSION"), "w") as f:
    f.write("v2\n")
sh("git", "-C", rrepo, "commit", "-aqm", "v2")
open(os.path.join(rbd, "xenithium-server"), "w").write("ENGINE-V2")
open(os.path.join(rhome, "copies.env"), "w").write("XEN_NEW=1\n")
res = LIB.rollback(snap, rhome)
check("rollback: ok with nothing running", res["ok"] and res["healthy"] is None and not res["errors"])
check("rollback: HEAD restored to the old commit", head_of(rrepo) == rrepo_v1
      and open(os.path.join(rrepo, "VERSION")).read() == "v1\n")
check("rollback: engine binary restored byte-identically", sha(os.path.join(rbd, "xenithium-server")) == bin_sha
      and open(os.path.join(rbd, "xenithium-server")).read() == "ENGINE-V1")
check("rollback: state files restored", open(os.path.join(rhome, "copies.env")).read() == "XEN_DEMO=1\n")
# rollback of a tarball install (no .git): the code trees are restored from the snapshot
nrepo = os.path.join(WORK, "norepo")
os.makedirs(os.path.join(nrepo, "scripts", "b70"))
os.makedirs(os.path.join(nrepo, "models", "presets"))
open(os.path.join(nrepo, "scripts", "b70", "build.sh"), "w").write("#!/bin/sh\nv1\n")
open(os.path.join(nrepo, "models", "presets", "demo.env"), "w").write("XEN_DEMO=1\n")
nsnap, _ = LIB.create_snapshot(rhome, nrepo, rbd, os.path.join(rhome, "layout"), False)
LIB.apply_tarball_update(os.path.join(WORK, "rel.tar"), nrepo, good_sha)
res = LIB.rollback(nsnap, rhome)
check("rollback: tarball install restores the code trees from the snapshot",
      res["ok"] and open(os.path.join(nrepo, "scripts", "b70", "build.sh")).read() == "#!/bin/sh\nv1\n"
      and not os.path.exists(os.path.join(nrepo, "scripts.old")))

print("== section 3: engine staging, build-dir swap, smoke test, prune, CLI")

import contextlib, http.client, io as _io, socket


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def wait_health(port, t=15):
    end = time.time() + t
    while time.time() < end:
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=1); c.request("GET", "/health")
            r = c.getresponse(); r.read(); c.close()
            if r.status == 200:
                return True
        except OSError:
            pass
        time.sleep(0.2)
    return False


# stage_new_engine: the fake build.sh produces an engine in $BUILD; a failing build leaves nothing
srepo = os.path.join(WORK, "stagerepo")
os.makedirs(os.path.join(srepo, "scripts", "b70"))
with open(os.path.join(srepo, "scripts", "b70", "build.sh"), "w") as f:
    f.write("#!/bin/sh\n"
            "[ -n \"${FAKE_BUILD_FAIL:-}\" ] && { echo fake compile error >&2; exit 1; }\n"
            "mkdir -p \"$BUILD\"; printf '%s' \"${FAKE_ENGINE_TAG:-E1}\" > \"$BUILD/xenithium-server\"\n"
            "chmod +x \"$BUILD/xenithium-server\"\n")
os.chmod(os.path.join(srepo, "scripts", "b70", "build.sh"), 0o755)
os.environ["FAKE_ENGINE_TAG"] = "ENGINE-NEW"
sbd = os.path.join(WORK, "stagebuild")
staged = LIB.stage_new_engine(srepo, os.path.join(srepo, "scripts"), sbd)
check("stage_new_engine: builds into build_dir.new with the engine files",
      staged == sbd + ".new" and open(os.path.join(staged, "xenithium-server")).read() == "ENGINE-NEW")
os.environ["FAKE_BUILD_FAIL"] = "1"
try:
    LIB.stage_new_engine(srepo, os.path.join(srepo, "scripts"), sbd)
    check("stage_new_engine: a failed build raises and removes the staged dir", False)
except LIB.UpdateError as e:
    check("stage_new_engine: a failed build raises and removes the staged dir",
          e.code == LIB.EXIT_FAILED and not os.path.exists(sbd + ".new"))
del os.environ["FAKE_BUILD_FAIL"]
empty_repo = os.path.join(WORK, "emptyrepo")
os.makedirs(empty_repo)
try:
    LIB.stage_new_engine(empty_repo, os.path.join(empty_repo, "scripts"), os.path.join(WORK, "eb"))
    check("stage_new_engine: no build.sh and no fetch script refuses plainly", False)
except LIB.UpdateError as e:
    check("stage_new_engine: no build.sh and no fetch script refuses plainly", "build.sh" in str(e))

# stage_new_engine: layout env vars (NEO_DIR, ZE_LOADER_DIR, XEN_ONEAPI, XEN_DNNL_ROOT) + progress streaming + log tee
erepo = os.path.join(WORK, "envstagerepo")
os.makedirs(os.path.join(erepo, "scripts", "b70"))
env_dump = os.path.join(WORK, "env-build.txt")
fetch_dump = os.path.join(WORK, "env-fetch.txt")
with open(os.path.join(erepo, "scripts", "bline-engine-fetch.py"), "w") as f:
    f.write("#!/usr/bin/env python3\nimport json, os, sys\n"
            "open(%r, 'w').write(json.dumps({'argv': sys.argv[1:], 'NEO_DIR': os.environ.get('NEO_DIR'), "
            "'ZE_LOADER_DIR': os.environ.get('ZE_LOADER_DIR'), 'XEN_ONEAPI': os.environ.get('XEN_ONEAPI'), "
            "'XEN_DNNL_ROOT': os.environ.get('XEN_DNNL_ROOT')}))\n"
            "sys.exit(3)\n" % fetch_dump)
os.chmod(os.path.join(erepo, "scripts", "bline-engine-fetch.py"), 0o755)
with open(os.path.join(erepo, "scripts", "b70", "build.sh"), "w") as f:
    f.write("#!/bin/sh\n"
            "printf 'NEO=%%s|ZE=%%s|ONEAPI=%%s|DNNL=%%s\\n' \"$NEO_DIR\" \"$ZE_LOADER_DIR\" \"$XEN_ONEAPI\" \"$XEN_DNNL_ROOT\" > %r\n"
            "echo '-- Configuring done'\n"
            "echo '[1/4] Building CXX object a.o'\n"
            "echo '[4/4] Linking CXX executable xenithium-server'\n"
            "echo '100%% tests passed, 0 tests failed out of 52'\n"
            "mkdir -p \"$BUILD\"; printf 'E-ENV' > \"$BUILD/xenithium-server\"; chmod +x \"$BUILD/xenithium-server\"\n" % env_dump)
os.chmod(os.path.join(erepo, "scripts", "b70", "build.sh"), 0o755)
ehome = os.path.join(WORK, "envhome")
os.makedirs(ehome)
fake_lay = {
    "neo_dir": "/opt/custom-neo-26.44",
    "ze_loader": "/opt/custom-ze-1.34",
    "xen_oneapi": "/opt/custom-oneapi-2026.2",
    "xen_dnnl_root": "/opt/custom-dnnl-3.13",
}
ebuf = _io.StringIO()
with contextlib.redirect_stdout(ebuf):
    staged_env = LIB.stage_new_engine(erepo, os.path.join(erepo, "scripts"), os.path.join(WORK, "envbuild"),
                                      layout=fake_lay, bline_home=ehome)
out_env = ebuf.getvalue()
fdump = json.loads(open(fetch_dump).read())
log_txt = open(os.path.join(ehome, "logs", "update-build.log")).read()
check("stage_new_engine: forwards layout env vars to check-compat (--neo-dir + env)",
      fdump["NEO_DIR"] == "/opt/custom-neo-26.44" and fdump["ZE_LOADER_DIR"] == "/opt/custom-ze-1.34"
      and fdump["XEN_ONEAPI"] == "/opt/custom-oneapi-2026.2" and fdump["XEN_DNNL_ROOT"] == "/opt/custom-dnnl-3.13"
      and "--neo-dir" in fdump["argv"] and "/opt/custom-neo-26.44" in fdump["argv"])
check("stage_new_engine: forwards layout env vars to build.sh",
      open(env_dump).read().strip() == "NEO=/opt/custom-neo-26.44|ZE=/opt/custom-ze-1.34|ONEAPI=/opt/custom-oneapi-2026.2|DNNL=/opt/custom-dnnl-3.13")
check("stage_new_engine: tees build.sh output to $BLINE_HOME/logs/update-build.log and streams [build] progress",
      "[1/4] Building CXX object a.o" in log_txt and "[4/4] Linking CXX executable" in log_txt
      and "[build] 1/4 targets" in out_env and "[build] 4/4 targets" in out_env
      and "100% tests passed" in out_env and os.path.isfile(os.path.join(staged_env, "xenithium-server")))

# swap_build_dir without a running stack: the old dir is kept as build_dir.prev
old_bd = os.path.join(WORK, "swapbd")
os.makedirs(old_bd)
open(os.path.join(old_bd, "xenithium-server"), "w").write("OLD")
staged2 = os.path.join(WORK, "swapbd.new")
os.makedirs(staged2)
open(os.path.join(staged2, "xenithium-server"), "w").write("NEW")
prev = LIB.swap_build_dir(os.path.join(WORK, "swaprepo-not-used"), old_bd, staged2, os.path.join(WORK, "swaphome"), False)
check("swap_build_dir: new engine in place, old kept as .prev",
      prev == old_bd + ".prev" and open(os.path.join(old_bd, "xenithium-server")).read() == "NEW"
      and open(os.path.join(prev, "xenithium-server")).read() == "OLD")

# run_smoke_test against fake-backend.py: single copy, then through the router; the key never surfaces
FAKE = os.path.join(REPO, "tests", "install", "fake-backend.py")
ROUTER = os.path.join(REPO, "scripts", "bline-router.py")
KEY = "TESTKEY-DO-NOT-USE"
keyfile = os.path.join(WORK, "smoke-key")
with open(keyfile, "w") as f:
    f.write(KEY + "\n")
port = free_port()
hooks = {"FAKE_SMOKE_500": os.path.join(WORK, "hook-500"), "FAKE_SMOKE_EMPTY": os.path.join(WORK, "hook-empty"),
         "FAKE_NO_401": os.path.join(WORK, "hook-no401")}
be = subprocess.Popen([sys.executable, "-I", FAKE, "--port", str(port), "--name", "smoke1", "--key-file", keyfile],
                      env=dict(os.environ, **hooks))
check("smoke: fake backend comes up", wait_health(port))
lay = {"host": "127.0.0.1", "copy_host": "127.0.0.1", "keyfile": keyfile,
       "copies": [["copy1", "0", str(port), "-"]], "router_port": None}
smoke_home = os.path.join(WORK, "smokehome")
os.makedirs(smoke_home)
buf = _io.StringIO()
with contextlib.redirect_stdout(buf):
    LIB.run_smoke_test(lay, smoke_home, timeout_s=15)
check("smoke: single copy passes (200, non-empty answer, unauth 401)", "smoke test" in buf.getvalue())
check("smoke: the key is nowhere in the output", KEY not in buf.getvalue())


def smoke_fails(hook, want):
    open(hook, "w").close()
    try:
        buf = _io.StringIO()
        with contextlib.redirect_stdout(buf):
            LIB.run_smoke_test(lay, smoke_home, timeout_s=15)
        return False, buf.getvalue()
    except LIB.UpdateError as e:
        os.remove(hook)
        return want in str(e) and KEY not in str(e), str(e)


okflag, _ = smoke_fails(hooks["FAKE_SMOKE_500"], "HTTP 500")
check("smoke: FAKE_SMOKE_500 fails the chat question (key never in the message)", okflag)
okflag, _ = smoke_fails(hooks["FAKE_SMOKE_EMPTY"], "no answer text")
check("smoke: FAKE_SMOKE_EMPTY fails on an empty answer (key never in the message)", okflag)
okflag, _ = smoke_fails(hooks["FAKE_NO_401"], "401")
check("smoke: FAKE_NO_401 fails the unauthenticated check (key never in the message)", okflag)

rport = free_port()
rt = subprocess.Popen([sys.executable, "-I", ROUTER, "--listen", "127.0.0.1:%d" % rport, "--key-file", keyfile,
                       "--backend", "http://127.0.0.1:%d" % port],
                      env=dict(os.environ, **hooks))
check("smoke: router comes up with a healthy backend", wait_health(rport))
lay_r = dict(lay, host="127.0.0.1", router_port=str(rport))
buf = _io.StringIO()
with contextlib.redirect_stdout(buf):
    LIB.run_smoke_test(lay_r, smoke_home, timeout_s=20)
check("smoke: router mode passes", "smoke test" in buf.getvalue() and KEY not in buf.getvalue())
be.terminate(); rt.terminate(); be.wait(timeout=10); rt.wait(timeout=10)

# prune_backups: the newest N stay, the recorded success stays, the rest go
phome = os.path.join(WORK, "prunehome")
bdir = os.path.join(phome, "backups")
os.makedirs(bdir)
names = ["update-20260101T00000%dB" % i for i in range(1, 6)]
for n in names:
    os.makedirs(os.path.join(bdir, n))
for n in ("settings-20260101T000001A", "settings-20260101T000002A", "settings-20260101T000003A"):
    os.makedirs(os.path.join(bdir, n))
with open(os.path.join(bdir, "last-successful-update"), "w") as f:
    f.write(names[2] + "\n")          # the third-oldest update snapshot is the recorded success
removed = LIB.prune_backups(phome, 2)
left = sorted(os.listdir(bdir))
check("prune_backups: keeps the newest 2 and the recorded success, removes the rest",
      names[2] in left and names[3] in left and names[4] in left
      and names[0] not in left and names[1] not in left
      and names[0] in removed and names[1] in removed and names[2] not in removed)
check("prune_backups: covers settings-* too (newest kept)",
      "settings-20260101T000002A" in os.listdir(bdir) and "settings-20260101T000003A" in os.listdir(bdir)
      and "settings-20260101T000001A" not in os.listdir(bdir))

# N1 sibling: the smoke-test HTTP helpers must ignore HTTP_PROXY/http_proxy and never follow a 3xx,
# so the Bearer key can never reach a proxy or a redirect target; IPv6 hosts are bracketed in URLs.
import http.client, http.server, threading, urllib.request

_trap_hits = []        # every request the trap "proxy" sees (path, lowercased header names)
_target_hits = []      # every request the 302 redirect target sees


class _TrapProxyHandler(http.server.BaseHTTPRequestHandler):
    def _record(self):
        _trap_hits.append((self.path, {k.lower() for k in self.headers}))
        self.send_response(502)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_CONNECT = _record

    def log_message(self, *a):
        pass


class _RedirectTargetHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        _target_hits.append((self.path, {k.lower() for k in self.headers}))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


_redir_port = [0]


class _RedirectorHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(302)
        self.send_header("Location", "http://127.0.0.1:%d/steal" % _redir_port[0])
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


_trap_srv = http.server.HTTPServer(("127.0.0.1", 0), _TrapProxyHandler)
_target_srv = http.server.HTTPServer(("127.0.0.1", 0), _RedirectTargetHandler)
_redir_port[0] = _target_srv.server_address[1]
_redir_srv = http.server.HTTPServer(("127.0.0.1", 0), _RedirectorHandler)
_srv_threads = [threading.Thread(target=s.serve_forever, daemon=True)
                for s in (_trap_srv, _target_srv, _redir_srv)]
for _t in _srv_threads:
    _t.start()
_PROXY_KEYS = ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY",
               "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY")
_saved_proxy_env = {k: os.environ.get(k) for k in _PROXY_KEYS}
try:
    for _k in ("http_proxy", "HTTP_PROXY"):
        os.environ[_k] = "http://127.0.0.1:%d" % _trap_srv.server_address[1]
    for _k in ("no_proxy", "NO_PROXY"):
        os.environ.pop(_k, None)
    # Drop any global opener a sibling test may have installed: urllib.request caches the opener it
    # builds, so a no-proxy global would hide the env proxies and let bare urlopen() slip past the trap.
    urllib.request.install_opener(None)
    try:
        LIB._http("GET", "http://127.0.0.1:1/v1/models",
                  headers={"Authorization": "Bearer update-secret-probe"}, timeout=2)
        _proxied = False
    except (OSError, http.client.HTTPException):
        _proxied = True                      # refused :1 directly == the proxy was NOT used
    check("N1: _http ignores HTTP_PROXY (connect to :1 fails, trap proxy sees 0 requests)",
          _proxied and len(_trap_hits) == 0)
    check("N1: trap proxy saw 0 Authorization headers",
          not any("authorization" in hs for _, hs in _trap_hits))
    check("N1: _health_ok ignores HTTP_PROXY (False, trap proxy still sees 0 requests)",
          LIB._health_ok("127.0.0.1", 1, timeout=2) is False and len(_trap_hits) == 0)
    _code302, _ = LIB._http("GET", "http://127.0.0.1:%d/v1/models" % _redir_srv.server_address[1],
                            headers={"Authorization": "Bearer update-secret-probe"}, timeout=2)
    check("N1: _http reports the 302 itself instead of following it", _code302 == 302)
finally:
    for _k, _v in _saved_proxy_env.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
    urllib.request.install_opener(None)
    for _s in (_trap_srv, _target_srv, _redir_srv):
        _s.shutdown()
        _s.server_close()
    for _t in _srv_threads:
        _t.join(5)
check("N1: the 302 redirect target saw 0 requests (0 Authorization headers)", len(_target_hits) == 0)
check("N1: _url_host brackets a bare IPv6 host and leaves IPv4 alone",
      LIB._url_host("::1") == "[::1]" and LIB._url_host("127.0.0.1") == "127.0.0.1"
      and LIB._url_host("[::1]") == "[::1]")

# cmd_update: failures that are not UpdateError must still roll back; exit codes 3 and 4; non-TTY refusal
import io as _io2, subprocess as _sp
print("== section 4: cmd_update rollback gap, exit codes 3/4, non-TTY refusal")


def mk_update_env(tag, running=False):
    bare_u, clone_u = mkremote("cu-" + tag, V1)
    pusher = os.path.join(WORK, "cu-%s-pusher" % tag)
    sh("git", "clone", "-q", bare_u, pusher)
    sh("git", "-C", pusher, "config", "user.email", "t@t")
    sh("git", "-C", pusher, "config", "user.name", "t")
    with open(os.path.join(pusher, "VERSION"), "w") as f:
        f.write("v2\n")
    sh("git", "-C", pusher, "commit", "-aqm", "v2")
    sh("git", "-C", pusher, "push", "-q", "origin", "HEAD")
    uh = os.path.join(WORK, "cu-%s-home" % tag)
    ub = os.path.join(WORK, "cu-%s-build" % tag)
    os.makedirs(os.path.join(uh, "run"), exist_ok=True)
    os.makedirs(ub, exist_ok=True)
    open(os.path.join(ub, "xenithium-server"), "w").write("ENGINE-V1")
    open(os.path.join(uh, "layout"), "w").write("repo=%s\nbuild=%s\n" % (clone_u, ub))
    return clone_u, uh, {"bline_home": uh, "yes": True}


def run_cu(opts):
    buf = _io2.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = LIB.cmd_update(opts)
    return rc, buf.getvalue()


_orig = {n: getattr(LIB, n) for n in ("stage_new_engine", "swap_build_dir", "rollback", "was_running")}


def restore():
    for n, f in _orig.items():
        setattr(LIB, n, f)


# 1. OSError after the code is applied: rolled back, exit 1, old commit restored
cu_repo, cu_home, o = mk_update_env("oserr")
v1sha = head_of(cu_repo)
def _raise_os(*a, **k):
    raise OSError(28, "No space left on device")
LIB.stage_new_engine = _raise_os
rc, out = run_cu(o)
restore()
check("cmd_update: OSError after apply -> exit 1, rolled back to the old commit",
      rc == 1 and head_of(cu_repo) == v1sha and "rolled back" in out and "OSError" in out)

# 2. TimeoutExpired during the swap: rollback runs and restarts the stack that was running
cu_repo, cu_home, o = mk_update_env("timeout")
seen = {}
def _raise_to(*a, **k):
    raise _sp.TimeoutExpired("bline-ctl stop", 300)
def _fake_rb(snap, bhome, health_timeout=60, restart=None):
    seen["restart"] = restart
    return {"ok": True, "healthy": True, "errors": []}
LIB.stage_new_engine = lambda *a, **k: os.path.join(WORK, "staged-none")
LIB.swap_build_dir = _raise_to
LIB.rollback = _fake_rb
LIB.was_running = lambda bh: True
rc, out = run_cu(o)
restore()
check("cmd_update: TimeoutExpired in the swap -> exit 1 and rollback called with restart=True",
      rc == 1 and seen.get("restart") is True and "TimeoutExpired" in out)

# 3. exit code 3: rolled back but the old stack is not healthy
cu_repo, cu_home, o = mk_update_env("exit3")
LIB.stage_new_engine = _raise_os
LIB.rollback = lambda *a, **k: {"ok": True, "healthy": False, "errors": []}
LIB.was_running = lambda bh: True
rc, out = run_cu(o)
restore()
check("cmd_update: old stack unhealthy after rollback -> exit 3", rc == LIB.EXIT_UNHEALTHY == 3)

# 4. exit code 4: the rollback itself errored
cu_repo, cu_home, o = mk_update_env("exit4")
LIB.stage_new_engine = _raise_os
LIB.rollback = lambda *a, **k: {"ok": False, "healthy": None, "errors": ["boom"]}
rc, out = run_cu(o)
restore()
check("cmd_update: rollback errors -> exit 4 with manual-recovery text",
      rc == LIB.EXIT_ROLLBACK_ERROR == 4 and "manual recovery" in out)

# 5. non-TTY without --yes: refused with exit 2, nothing changed
cu_repo, cu_home, o = mk_update_env("notty")
notty_v1 = head_of(cu_repo)  # this repository's own head before the refused update (not the first fake repo's)
o.pop("yes")
old_stdin = sys.stdin
sys.stdin = _io2.StringIO("y\n")
try:
    LIB.cmd_update(o)
    refused = None
except LIB.UpdateError as e:
    refused = e
finally:
    sys.stdin = old_stdin
check("cmd_update: non-TTY without --yes refused with exit 2, tree unchanged",
      refused is not None and refused.code == LIB.EXIT_PREFLIGHT and "--yes" in str(refused)
      and head_of(cu_repo) == notty_v1)

# the thin CLI: --help works, update without a layout refuses with exit 2
cli = os.path.join(REPO, "scripts", "bline-update.py")
p = subprocess.run([sys.executable, "-I", cli, "--help"], capture_output=True, text=True,
                   env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
check("CLI: --help lists the update flags", p.returncode == 0 and "--tarball-sha256" in p.stdout and "--no-restart" in p.stdout)
p = subprocess.run([sys.executable, "-I", cli, "update", "--bline-home", os.path.join(WORK, "nolayout"), "--yes"],
                   capture_output=True, text=True, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
check("CLI: update without a layout refuses with exit 2", p.returncode == 2 and "no repository" in p.stdout)

print()
print("%d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
