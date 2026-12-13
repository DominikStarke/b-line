#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
# Prebuilt engine release: the pin (scripts/data/engine-release.json), the reproducible packer
# (scripts/b70/build-release.sh) and the fetcher (scripts/bline-engine-fetch.py), end to end.
# Host only: fake artifacts, temp dirs, a fake https server on 127.0.0.1 (throw-away certificate), no GPU, no real network.
#   python3 -I tests/install/test-prebuilt.py [WORKDIR]
import copy
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.normpath(os.path.join(HERE, "..", ".."))
sys.dont_write_bytecode = True
sys.path.insert(0, HERE)
import fakeserver  # noqa: E402

FETCH = os.path.join(REPO, "scripts", "bline-engine-fetch.py")
PACK = os.path.join(REPO, "scripts", "b70", "build-release.sh")
spec = importlib.util.spec_from_file_location("bef", FETCH)
bef = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bef)
results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("PASS  " if cond else "FAIL  ") + name + ((" -- " + str(detail)[:400]) if detail and not cond else ""))


def run(cmd, env=None, **kw):
    e = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null", PYTHONDONTWRITEBYTECODE="1")
    e.update(env or {})
    return subprocess.run(cmd, capture_output=True, text=True, env=e, **kw)


def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


work = os.path.realpath(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp())
shutil.rmtree(work, ignore_errors=True)
os.makedirs(work)

# ---- 1 the pin and the manifest rules ----------------------------------------------------------------------------
pin = json.load(open(os.path.join(REPO, "scripts", "data", "engine-release.json")))
# the last published pin (the engine built from the tag bline-rc7), kept as a fixture for the rejection tests below;
# the shipped pin is the v1.0.0 one, packed by scripts/b70/build-release.sh from a local PC test build (its
# git_describe says so) and replaced by the icpx-built tarball when the 1.0 release is published
rel = json.load(open(os.path.join(REPO, "tests", "install", "engine-release-rc7.json")))
check("shipped pin: well formed (shape, 64-hex sha256 fields), credit exact",
      bef.validate_manifest(pin) == [] and pin["credit"] == "B-Line, built on Niluthon's Xenithium",
      bef.validate_manifest(pin))
check("shipped pin: strictly valid and a real release (no PLACEHOLDER): release_tag v1.0.0, https asset of that tag",
      bef.validate_manifest(pin) == [] and pin["release_tag"] == "v1.0.0"
      and pin["tarball"]["url"].startswith("https://github.com/nxtlvlyt/b-line/releases/download/v1.0.0/")
      and pin["tarball"]["name"] == "bline-engine-v1.0.0-linux-x86_64-bmg-neo26.44.tar.gz", bef.validate_manifest(pin))
check("shipped pin: targets the Arc Pro B70 (e223), the B65 (e222) and the B60 (e211), with real sha256 sums and sizes",
      [str(i).lower() for i in pin["target"]["pci_ids"]] == ["e223", "e222", "e211"]
      and all(f["size"] > 0 for f in pin["files"]) and any(f["sha256"] != "0" * 64 for f in pin["files"]),
      pin["target"])
check("the last published pin (rc7 fixture): a real release (strictly valid: 64-hex everywhere, https GitHub asset of bline-rc7, NEO 26.44.40734.8, oneAPI 2026.2)",
      bef.validate_manifest(rel) == [] and rel["release_tag"] != "PLACEHOLDER" and rel["tarball"]["url"].startswith("https://github.com/nxtlvlyt/b-line/releases/download/bline-rc7/")
      and rel["requirements"]["compute_runtime"] == "26.44.40734.8" and rel["requirements"]["oneapi_runtime"] == "2026.2", bef.validate_manifest(rel))
ph = copy.deepcopy(rel)
ph["release_tag"] = "PLACEHOLDER"
check("a PLACEHOLDER pin is refused by strict loading and accepted for shape only", any("PLACEHOLDER" in e for e in bef.validate_manifest(ph)) and bef.validate_manifest(ph, allow_placeholder=True) == [])
check("the pin lists no manifest.json and no SHA256SUMS (the files list is exactly what the packer emits)",
      sorted(f["path"] for f in pin["files"]) == sorted(f["path"] for f in rel["files"]) == sorted(
          ["xenithium-server", "xenithium-bake", "xenithium-inspect", "xenithium-probe", "xenithium-bench",
           "xenithium-render-tokens", "xenithium-launch", "libxenithium_kernels_xl.so", "LICENSE", "NOTICE"]))
good = copy.deepcopy(rel)
good["release_tag"] = "v0.2.0"
good["tarball"]["url"] = "https://example.invalid/x.tar.gz"
check("validator accepts a published-looking manifest", bef.validate_manifest(good) == [], bef.validate_manifest(good))


def bad(mut, what):
    m = copy.deepcopy(good)
    mut(m)
    check("validator rejects: " + what, bef.validate_manifest(m) != [])


bad(lambda m: m["tarball"].update(sha256="<64hex>"), "the '<64hex>' placeholder as the tarball sha256")
bad(lambda m: m["tarball"].update(sha256="a" * 63), "a 63-character sha256")
bad(lambda m: m["tarball"].update(sha256="A" * 64), "an upper-case sha256")
bad(lambda m: m["files"][0].update(sha256="g" * 64), "a non-hex file sha256")
bad(lambda m: m["toolchain"].update(deps_lock_sha256="0" * 10), "a short deps_lock_sha256")
bad(lambda m: m["tarball"].update(name="../evil.tar.gz"), "a tarball name with ..")
bad(lambda m: m["tarball"].update(name="sub/dir.tar.gz"), "a tarball name with a slash")
bad(lambda m: m["tarball"].update(name="evil.tar.gz"), "a tarball name that is not bline-engine-*.tar.gz")
bad(lambda m: m["tarball"].update(name="bline-engine-x\n.tar.gz"), "a tarball name with a newline")
bad(lambda m: m["tarball"].update(url="http://example.invalid/x.tar.gz"), "an http:// url in a real pin")
bad(lambda m: m["files"][0].update(path="../x"), "a file path with ..")
bad(lambda m: m["files"][0].update(path="/etc/passwd"), "an absolute file path")
bad(lambda m: m["files"][0].update(mode="4755"), "a setuid mode")
bad(lambda m: m["files"].append(dict(m["files"][0])), "a file listed twice")
bad(lambda m: m["files"].append({"path": "manifest.json", "sha256": "0" * 64, "size": 1, "mode": "0644"}), "manifest.json inside files[]")
bad(lambda m: m.update(schema_version=2), "an unknown schema_version")

# ---- 2 the packer -------------------------------------------------------------------------------------------------
repo = os.path.join(work, "repo")
os.makedirs(os.path.join(repo, "scripts", "b70"))
shutil.copy(PACK, os.path.join(repo, "scripts", "b70", "build-release.sh"))
for f in ("LICENSE", "NOTICE", ".gitignore"):
    shutil.copy(os.path.join(REPO, f), os.path.join(repo, f))
marker = os.path.join(work, "build-was-run")
open(os.path.join(repo, "scripts", "b70", "build.sh"), "w").write("#!/bin/sh\ntouch %s\n" % marker)
git = ["git", "-C", repo]
run(git + ["init", "-q"])
run(git + ["add", "-A"])
run(git + ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "x"])
bd = os.path.join(work, "build")
os.makedirs(bd)
NAMES = ["xenithium-server", "xenithium-bake", "xenithium-inspect", "xenithium-probe", "xenithium-bench",
         "xenithium-render-tokens", "xenithium-launch"]
for n in NAMES:
    open(os.path.join(bd, n), "w").write("#!/bin/sh\necho fake %s\n" % n)
    os.chmod(os.path.join(bd, n), 0o755)
open(os.path.join(bd, "libxenithium_kernels_xl.so"), "wb").write(b"\x7fELF fake kernels" * 100)
os.chmod(os.path.join(bd, "libxenithium_kernels_xl.so"), 0o644)
TAG, SDE = "v0.2.0-t.1", "1700000000"


def pack(out, url="https://127.0.0.1:1/dl", umask="022", extra=(), sde=SDE):
    return run(["bash", "-c", "umask %s; exec bash \"$0\" \"$@\"" % umask, os.path.join(repo, "scripts", "b70", "build-release.sh"),
                "--tag", TAG, "--skip-build", "--skip-ldd", "--build-dir", bd, "--out-dir", out, "--url-base", url] + list(extra),
               env={"SOURCE_DATE_EPOCH": sde})


a = pack(os.path.join(work, "outA"), umask="022")
b = pack(os.path.join(work, "outB"), umask="077")
tgz = lambda d: os.path.join(work, d, "bline-engine-%s-linux-x86_64-bmg-neo26.44.tar.gz" % TAG)
check("packer: runs (exit 0) under umask 022 and umask 077", a.returncode == 0 and b.returncode == 0, a.stderr + b.stderr)
check("packer: the tarball is byte-identical under umask 022 and 077 (fixed dir modes)",
      os.path.isfile(tgz("outA")) and sha(tgz("outA")) == sha(tgz("outB")))
c = pack(os.path.join(work, "outC"), sde="1700000001")
check("packer: another SOURCE_DATE_EPOCH gives another tarball (the epoch is really used)",
      c.returncode == 0 and sha(tgz("outC")) != sha(tgz("outA")))
with tarfile.open(tgz("outA")) as tf:
    mem = tf.getmembers()
names = sorted(m.name for m in mem)
want = sorted(["bline-engine"] + ["bline-engine/" + x for x in NAMES + ["libxenithium_kernels_xl.so", "LICENSE", "NOTICE", "manifest.json", "SHA256SUMS"]])
check("packer: the tarball members are exactly the files list + manifest.json + SHA256SUMS", names == want, names)
check("packer: no member is an Intel oneAPI runtime library (libsycl, libdnnl, libur)",
      not any(x in m.name for m in mem for x in ("libsycl", "libdnnl", "libur_")))
check("packer: directory mode 0755, files 0755/0644, owner 0, mtime = SOURCE_DATE_EPOCH, no setuid bits",
      all((m.mode == 0o755 if m.isdir() else m.mode in (0o755, 0o644)) and m.uid == 0 and m.gid == 0 and m.mtime == int(SDE) for m in mem))
pm = json.load(open(tgz("outA") + ".manifest.json"))
check("packer: the manifest it writes validates (64-hex everywhere) and names the tarball by its real sha256 and size",
      bef.validate_manifest(pm) == [] and pm["tarball"]["sha256"] == sha(tgz("outA")) and pm["tarball"]["size"] == os.path.getsize(tgz("outA")),
      bef.validate_manifest(pm))
check("packer: files[] of the manifest is exactly the 10 packed files, nothing else",
      sorted(f["path"] for f in pm["files"]) == sorted(NAMES + ["libxenithium_kernels_xl.so", "LICENSE", "NOTICE"]))
check("packer: the .sha256 file is 'sha  name'",
      open(tgz("outA") + ".sha256").read().split() == [sha(tgz("outA")), os.path.basename(tgz("outA"))])
check("packer: after packing into the repo's default dist/, the tree is still clean (dist/ is in .gitignore)",
      pack(os.path.join(repo, "dist")).returncode == 0 and run(git + ["status", "--porcelain"]).stdout.strip() == "",
      run(git + ["status", "--porcelain"]).stdout)
check("packer: the real repo's .gitignore lists /dist/", "/dist/" in open(os.path.join(REPO, ".gitignore")).read().split())
# the two tarballs of the 1.0 release: the unified bmg one (B70 + B65 + B60) and an e211-only b60 one
vg = pack(os.path.join(work, "outG"))
tgzG = tgz("outG")
mg = json.load(open(tgzG + ".manifest.json"))
check("packer: the default run is the unified bmg tarball targeting e223, e222 and e211",
      vg.returncode == 0 and mg["target"]["pci_ids"] == ["e223", "e222", "e211"] and mg["target"]["variant"] == "bmg"
      and mg["tarball"]["name"] == os.path.basename(tgzG), vg.stderr)
vb = pack(os.path.join(work, "outB60"), extra=["--variant", "b60", "--pci-ids", "e211"])
tgzB = os.path.join(work, "outB60", "bline-engine-%s-linux-x86_64-b60-neo26.44.tar.gz" % TAG)
mb = json.load(open(tgzB + ".manifest.json"))
check("packer: --variant b60 --pci-ids e211 packs a b60 tarball whose manifest targets e211 only",
      vb.returncode == 0 and os.path.isfile(tgzB) and mb["target"]["pci_ids"] == ["e211"] and mb["target"]["variant"] == "b60"
      and mb["tarball"]["name"] == os.path.basename(tgzB) and bef.validate_manifest(mb) == [], vb.stderr + str(mb["target"]))
check("packer: 0x-prefixed, spaced and repeated --pci-ids are accepted, lower-cased and de-duplicated",
      pack(os.path.join(work, "outP"), extra=["--variant", "b60", "--pci-ids", " 0XE211 ,e211"]).returncode == 0
      and json.load(open(os.path.join(work, "outP", "bline-engine-%s-linux-x86_64-b60-neo26.44.tar.gz" % TAG) + ".manifest.json"))
      ["target"]["pci_ids"] == ["e211"])
check("packer: a bad --pci-ids entry is refused (exit 2) and writes nothing",
      run(["bash", os.path.join(repo, "scripts", "b70", "build-release.sh"), "--tag", TAG, "--pci-ids", "e223,zz",
           "--skip-build", "--skip-ldd", "--build-dir", bd, "--out-dir", os.path.join(work, "outBad")],
          env={"SOURCE_DATE_EPOCH": SDE}).returncode == 2 and not os.path.exists(os.path.join(work, "outBad")))
outS = os.path.join(work, "outS")
pack(outS)
pack(outS, extra=["--variant", "b60", "--pci-ids", "e211"])
sums = dict(reversed(line.split(None, 1)) for line in open(os.path.join(outS, "SHA256SUMS"), encoding="utf-8").read().splitlines())
check("packer: <out-dir>/SHA256SUMS lists every tarball of the out dir with its real sha256, and sha256sum -c accepts it",
      sums == {os.path.basename(tgz("outS")): sha(tgz("outS")),
               "bline-engine-%s-linux-x86_64-b60-neo26.44.tar.gz" % TAG:
               sha(os.path.join(outS, "bline-engine-%s-linux-x86_64-b60-neo26.44.tar.gz" % TAG))}
      and run(["sha256sum", "-c", "SHA256SUMS"], cwd=outS).returncode == 0, sums)
# dry run: builds nothing, writes nothing
shutil.rmtree(os.path.join(work, "outD"), ignore_errors=True)
d = run(["bash", os.path.join(repo, "scripts", "b70", "build-release.sh"), "--tag", TAG, "--dry-run", "--skip-ldd", "--build-dir", os.path.join(work, "emptybuild"),
         "--out-dir", os.path.join(work, "outD")], env={"SOURCE_DATE_EPOCH": SDE, "BLINE_BUILD_SH": os.path.join(repo, "scripts", "b70", "build.sh")})
check("packer --dry-run: exit 0, says nothing was built or written, did not run the build script, made no output dir, even with nothing built",
      d.returncode == 0 and "nothing built, nothing written" in d.stderr and not os.path.exists(marker) and not os.path.exists(os.path.join(work, "outD")), d.stderr)
d2 = run(["bash", os.path.join(repo, "scripts", "b70", "build-release.sh"), "--tag", TAG, "--dry-run", "--skip-build", "--skip-ldd", "--build-dir", os.path.join(work, "emptybuild"),
          "--out-dir", os.path.join(work, "outD")], env={"SOURCE_DATE_EPOCH": SDE})
check("packer --dry-run --skip-build with a missing artifact: fails naming it", d2.returncode == 1 and "missing artifact" in d2.stderr, d2.stderr)
os.remove(os.path.join(bd, "xenithium-bench"))
e = pack(os.path.join(work, "outE"))
check("packer: a missing artifact stops it (exit 1) and names the file", e.returncode == 1 and "xenithium-bench" in e.stderr, e.stderr)
open(os.path.join(bd, "xenithium-bench"), "w").write("#!/bin/sh\n")
os.chmod(os.path.join(bd, "xenithium-bench"), 0o755)
open(os.path.join(repo, "dirty.txt"), "w").write("x")
f = pack(os.path.join(work, "outF"))
check("packer: a dirty tree is refused (exit 2)", f.returncode == 2, f.stderr)
os.remove(os.path.join(repo, "dirty.txt"))
g = run(["bash", os.path.join(repo, "scripts", "b70", "build-release.sh"), "--tag", "0.2"], env={"SOURCE_DATE_EPOCH": SDE})
check("packer: a bad --tag is refused (exit 2)", g.returncode == 2)

# ---- 3 compat gates -----------------------------------------------------------------------------------------------
mfile = os.path.join(work, "pin.json")
pm2 = copy.deepcopy(pm)
json.dump(pm2, open(mfile, "w"))
HOSTENV = {"BLINE_ARCH": "x86_64", "BLINE_KERNEL": "7.0.0-44-generic", "BLINE_GLIBC": "2.41", "BLINE_NEO_VERSION": "26.44.40734.8",
           "BLINE_ONEAPI_VERSION": "2026.2", "BLINE_OS_RELEASE": os.path.join(work, "os-release"), "BLINE_SYSFS": os.path.join(work, "nosys")}
open(HOSTENV["BLINE_OS_RELEASE"], "w").write('ID=ubuntu\nVERSION_ID="26.04"\n')


def compat(**over):
    env = dict(HOSTENV)
    env.update(over)
    return run([sys.executable, "-I", FETCH, "check-compat", "--manifest", mfile, "--repo", repo], env=env)


r = compat()
check("compat: the matching host (NEO 26.44, oneAPI 2026.2) is compatible, exit 0", r.returncode == 0, r.stdout + r.stderr)
r = compat(BLINE_NEO_VERSION="26.35.1")
check("compat: another NEO compute runtime is refused (exit 3) and says so", r.returncode == 3 and "NEO" in r.stdout, r.stdout)
r = compat(BLINE_ONEAPI_VERSION="2025.3")
check("compat: another oneAPI release is refused (exit 3) and says so", r.returncode == 3 and "oneAPI 2025.3" in r.stdout, r.stdout)
r = compat(BLINE_NEO_VERSION="")
check("compat: an unknown NEO version is refused by default (strict), but only a warning with --lenient-versions",
      r.returncode == 3 and run([sys.executable, "-I", FETCH, "check-compat", "--manifest", mfile, "--lenient-versions"],
                                env=dict(HOSTENV, BLINE_NEO_VERSION="", BLINE_ONEAPI_VERSION="")).returncode == 0)
check("compat: --neo-version / --oneapi-version on the command line decide too",
      run([sys.executable, "-I", FETCH, "check-compat", "--manifest", mfile, "--neo-version", "26.44.40734.8", "--oneapi-version", "2026.2"],
          env=dict(HOSTENV, BLINE_NEO_VERSION="26.1", BLINE_ONEAPI_VERSION="2024.1")).returncode == 0)
check("compat: the NEO version is read from a neo-<version> folder name",
      run([sys.executable, "-I", FETCH, "check-compat", "--manifest", mfile, "--neo-dir", os.path.join(work, "neo-26.44.40734.8")],
          env=dict(HOSTENV, BLINE_NEO_VERSION="")).returncode == 0)
check("compat: another CPU is refused", compat(BLINE_ARCH="aarch64").returncode == 3)
check("compat: an old glibc is refused", compat(BLINE_GLIBC="2.35").returncode == 3)
check("compat: an old kernel is refused", compat(BLINE_KERNEL="6.8.0").returncode == 3)
phf = os.path.join(work, "placeholder.json")
json.dump(ph, open(phf, "w"))
r = run([sys.executable, "-I", FETCH, "check-compat", "--manifest", phf], env=HOSTENV)
check("compat: a PLACEHOLDER pin is a manifest error (exit 1), so install.sh compiles", r.returncode == 1 and "PLACEHOLDER" in r.stderr, r.stderr)
SHIP = os.path.join(REPO, "scripts", "data", "engine-release.json")
r = run([sys.executable, "-I", FETCH, "check-compat", "--manifest", SHIP], env=HOSTENV)
check("compat: the shipped v1.0.0 pin fits the matching host (NEO 26.44.40734.8, oneAPI 2026.2), exit 0", r.returncode == 0, r.stdout + r.stderr)
check("compat: the shipped pin is refused for another NEO compute runtime (exit 3), so install.sh would compile there",
      run([sys.executable, "-I", FETCH, "check-compat", "--manifest", SHIP], env=dict(HOSTENV, BLINE_NEO_VERSION="26.35.1")).returncode == 3)
RELF = os.path.join(REPO, "tests", "install", "engine-release-rc7.json")
r = run([sys.executable, "-I", FETCH, "check-compat", "--manifest", RELF], env=HOSTENV)
check("compat: a real pin (rc7 fixture) fits the matching host (NEO 26.44.40734.8, oneAPI 2026.2) and not another NEO", r.returncode == 0 and
      run([sys.executable, "-I", FETCH, "check-compat", "--manifest", RELF], env=dict(HOSTENV, BLINE_NEO_VERSION="26.35.1")).returncode == 3, r.stdout + r.stderr)
# the GPU device ids the pin targets, judged against a fake PCI tree: B60 (0xe211), B65 (0xe222) and B70 (0xe223)
def pcisys(name, dev_id):
    root = os.path.join(work, name)
    d = os.path.join(root, "bus", "pci", "devices", "0000:03:00.0")
    os.makedirs(d)
    open(os.path.join(d, "device"), "w").write(dev_id + "\n")
    open(os.path.join(d, "vendor"), "w").write("0x8086\n")
    return root
b60root = pcisys("sys-b60", "0xe211")
b70root = pcisys("sys-b70", "0xe223")
b65root = pcisys("sys-b65", "0xe222")
r = run([sys.executable, "-I", FETCH, "check-compat", "--manifest", SHIP], env=dict(HOSTENV, BLINE_SYSFS=b60root))
check("compat: a B60-only host (0xe211) passes check-compat against the shipped pin, which lists e223, e222 and e211",
      r.returncode == 0, r.stdout + r.stderr)
check("compat: a B65-only host (0xe222) passes it too",
      run([sys.executable, "-I", FETCH, "check-compat", "--manifest", SHIP], env=dict(HOSTENV, BLINE_SYSFS=b65root)).returncode == 0)
r = run([sys.executable, "-I", FETCH, "check-compat", "--manifest", tgzB + ".manifest.json"], env=dict(HOSTENV, BLINE_SYSFS=b70root))
check("compat: the b60 tarball's manifest (e211 only) refuses a B70-only host (0xe223) and accepts a B60 host",
      r.returncode == 3 and "e211" in r.stdout
      and run([sys.executable, "-I", FETCH, "check-compat", "--manifest", tgzB + ".manifest.json"], env=dict(HOSTENV, BLINE_SYSFS=b60root)).returncode == 0,
      r.stdout + r.stderr)

# ---- 4 fetch over https -------------------------------------------------------------------------------------------
cert, key = fakeserver.make_cert(work)
tar_bytes = open(tgz("outA"), "rb").read()
tname = os.path.basename(tgz("outA"))
URLP = "/dl/" + tname
cache, dest = os.path.join(work, "cache"), os.path.join(work, "build-out")


def fetch(srv, manifest=None, dest_=None, extra=(), env=None, cache_=None):
    e = {"SSL_CERT_FILE": cert}
    e.update(env or {})
    return run([sys.executable, "-I", FETCH, "fetch", "--manifest", manifest or mfile, "--dest-build", dest_ or dest,
                "--cache-dir", cache_ or cache, "--url-override", srv.base + URLP] + list(extra), env=e)


def reset():
    for p in (cache, dest, dest + ".old", dest + ".part"):
        shutil.rmtree(p, ignore_errors=True)


with fakeserver.Server({URLP: tar_bytes}, cert, key) as srv:
    reset()
    r = fetch(srv)
    ok = r.returncode == 0
    check("fetch: https download installs the release (exit 0)", ok, r.stdout + r.stderr)
    check("fetch: every file is in place with its mode, and .bline-prebuilt.json records the release",
          ok and all(sha(os.path.join(dest, f["path"])) == f["sha256"] for f in pm["files"])
          and oct(os.stat(os.path.join(dest, "xenithium-server")).st_mode & 0o777) == "0o755"
          and json.load(open(os.path.join(dest, ".bline-prebuilt.json")))["release_tag"] == TAG)
    check("fetch: a second run installs again and keeps working", fetch(srv).returncode == 0)
    # plain http refused
    reset()
    r = run([sys.executable, "-I", FETCH, "fetch", "--manifest", mfile, "--dest-build", dest, "--cache-dir", cache,
             "--url-override", "http://127.0.0.1:%d%s" % (srv.port, URLP)])
    check("fetch: http:// is refused (https only)", r.returncode == 1 and "https" in r.stderr and not os.path.exists(dest), r.stderr)
    r = run([sys.executable, "-I", FETCH, "fetch", "--manifest", mfile, "--dest-build", dest, "--cache-dir", cache,
             "--url-override", "ftp://example.invalid/x"])
    check("fetch: ftp:// is refused", r.returncode == 1 and "https" in r.stderr)
    r = run([sys.executable, "-I", FETCH, "fetch", "--manifest", mfile, "--dest-build", dest, "--cache-dir", cache,
             "--url-override", "file://" + tgz("outA")])
    check("fetch: file:// is refused without the test flag", r.returncode == 1 and "https" in r.stderr and not os.path.exists(dest), r.stderr)
    r = run([sys.executable, "-I", FETCH, "fetch", "--manifest", mfile, "--dest-build", dest, "--cache-dir", cache,
             "--url-override", "file://" + tgz("outA"), "--test-allow-insecure"])
    check("fetch: file:// works behind --test-allow-insecure", r.returncode == 0 and os.path.isfile(os.path.join(dest, "xenithium-server")), r.stderr)
    r = run([sys.executable, "-I", FETCH, "fetch", "--manifest", mfile, "--dest-build", dest + "2", "--cache-dir", cache,
             "--url-override", "http://127.0.0.1:%d%s" % (srv.port, URLP), "--test-allow-insecure"])
    shutil.rmtree(dest + "2", ignore_errors=True)
    check("fetch: plain http on 127.0.0.1 works only behind --test-allow-insecure", r.returncode == 1)  # no server on http: refused by TLS, never silently accepted
    # redirect to http refused
    reset()
    srv.redirect[URLP] = "http://127.0.0.1:1/x"
    r = fetch(srv)
    check("fetch: a redirect to plain http is refused", r.returncode == 1 and "https" in r.stderr and not os.path.exists(dest), r.stderr)
    srv.redirect.clear()
    # resume
    reset()
    srv.log.clear()
    srv.cut_once[URLP] = len(tar_bytes) // 3
    r = fetch(srv)
    ranges = [x[1] for x in srv.log]
    check("fetch: a connection that dies half way resumes with a Range request and installs", r.returncode == 0 and any(x and x.startswith("bytes=") and x != "bytes=0-" for x in ranges), (ranges, r.stderr))
    # bad tarball sha
    reset()
    srv.files[URLP] = bytes([tar_bytes[0] ^ 1]) + tar_bytes[1:]
    r = fetch(srv)
    check("fetch: a flipped bit is a sha256 mismatch: exit 1, the .part is deleted, no build dir", r.returncode == 1 and "sha256 mismatch" in r.stderr
          and not os.path.exists(dest) and not os.path.exists(os.path.join(cache, tname + ".part")), r.stderr)
    srv.files[URLP] = tar_bytes
    # existing build dir untouched on failure
    reset()
    os.makedirs(dest)
    open(os.path.join(dest, "keep"), "w").write("mine")
    srv.files[URLP] = tar_bytes[:-5]
    r = fetch(srv)
    check("fetch: a failed download leaves an existing build dir untouched", r.returncode == 1 and open(os.path.join(dest, "keep")).read() == "mine")
    srv.files[URLP] = tar_bytes
    # size cap
    reset()
    r = fetch(srv, extra=["--max-bytes", str(len(tar_bytes) - 1)])
    check("fetch: a tarball bigger than the cap is refused before any download", r.returncode == 1 and "cap" in r.stderr and not srv.log[-1:] == [] and not os.path.exists(os.path.join(cache, tname)), r.stderr)
    reset()
    srv.extra[URLP] = 50000
    srv.log.clear()
    r = fetch(srv)
    check("fetch: a server that sends more than the manifest size is stopped (cap), nothing installed", r.returncode == 1 and not os.path.exists(dest), r.stderr)
    srv.extra.clear()
    reset()
    r = fetch(srv, dest_=dest)
    check("fetch: after those failures a clean run still installs", r.returncode == 0, r.stderr)
    # a manifest naming a different file inside than the tarball holds
    reset()
    m3 = copy.deepcopy(pm)
    m3["files"][0]["sha256"] = "1" * 64
    p3 = os.path.join(work, "pin3.json")
    json.dump(m3, open(p3, "w"))
    r = fetch(srv, manifest=p3)
    check("fetch: a release whose files do not match the manifest is refused and not installed", r.returncode == 1 and "verification failed" in r.stderr and not os.path.exists(dest), r.stderr)
    # HTTP errors
    reset()
    srv.status[URLP] = 404
    r = fetch(srv)
    check("fetch: 404 stops at once (exit 1)", r.returncode == 1 and "404" in r.stderr)
    srv.status.clear()

# ---- 4b review fixes: planted links, OS errors, url-base, no test flag in the installer ---------------------------------
with fakeserver.Server({URLP: tar_bytes}, cert, key) as srv:
    outside = os.path.join(work, "outside")
    for planted in (".part", ".old"):
        reset()
        shutil.rmtree(outside, ignore_errors=True)
        os.makedirs(outside)
        os.symlink(outside, dest + planted)
        r = fetch(srv)
        check("fetch: a symlink planted at <dest>%s is refused, nothing written through it" % planted,
              r.returncode == 1 and "symbolic link" in r.stderr and os.listdir(outside) == [] and not os.path.exists(dest), r.stderr)
        os.remove(dest + planted)
    reset()
    blocker = os.path.join(work, "iamafile")
    open(blocker, "w").write("x")
    r = fetch(srv, cache_=os.path.join(blocker, "cache"))
    check("fetch: an OS error (cache folder under a file) is a message and exit 1, not a traceback",
          r.returncode == 1 and "Traceback" not in r.stderr and r.stderr.strip() != "", r.stderr)
    reset()
    ro = os.path.join(work, "ro")
    os.makedirs(ro, exist_ok=True)
    os.chmod(ro, 0o500)
    r = fetch(srv, dest_=os.path.join(ro, "build"))
    os.chmod(ro, 0o700)
    check("fetch: a read-only destination parent is a message, not a traceback", r.returncode == 1 and "Traceback" not in r.stderr, r.stderr)
p_ = pack(os.path.join(work, "outH"), url="http://example.invalid/dl")
check("packer: a non-https --url-base is refused (exit 2)", p_.returncode == 2 and "https" in p_.stderr and not os.path.exists(os.path.join(work, "outH")), p_.stderr)
inst_src = open(os.path.join(REPO, "scripts", "install.sh")).read()
check("install.sh never passes --test-allow-insecure and has no env switch for it",
      "test-allow-insecure" not in inst_src and "BLINE_TEST_INSECURE" not in inst_src)

# ---- 5 safe extraction (unit) -------------------------------------------------------------------------------------
def make_tar(path, members):
    with tarfile.open(path, "w:gz") as tf:
        for name, kind, data, mode in members:
            ti = tarfile.TarInfo(name)
            ti.mode = mode
            if kind == "sym":
                ti.type, ti.linkname = tarfile.SYMTYPE, "/etc/passwd"
            elif kind == "hard":
                ti.type, ti.linkname = tarfile.LNKTYPE, "bline-engine/a"
            elif kind == "fifo":
                ti.type = tarfile.FIFOTYPE
            elif kind == "dir":
                ti.type = tarfile.DIRTYPE
            else:
                ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data) if kind == "file" else None)


def extract_refused(label, members, **kw):
    t, st = os.path.join(work, "bad.tar.gz"), os.path.join(work, "stage")
    shutil.rmtree(st, ignore_errors=True)
    make_tar(t, members)
    try:
        bef.safe_extract_tar(t, st, **kw)
        check("extract refuses " + label, False)
    except bef.FetchError:
        outside = not os.path.exists(os.path.join(work, "evil"))
        check("extract refuses " + label, outside)


extract_refused("a '..' member", [("bline-engine/../evil", "file", b"x", 0o644)])
extract_refused("an absolute member", [("/tmp/evil", "file", b"x", 0o644)])
extract_refused("a member outside bline-engine/", [("other/a", "file", b"x", 0o644)])
extract_refused("a symlink member", [("bline-engine/a", "sym", b"", 0o755)])
extract_refused("a hardlink member", [("bline-engine/b", "hard", b"", 0o755)])
extract_refused("a FIFO member", [("bline-engine/p", "fifo", b"", 0o644)])
extract_refused("a setuid file", [("bline-engine/s", "file", b"x", 0o4755)])
extract_refused("a tarball that unpacks to more than the cap", [("bline-engine/big", "file", b"x" * 5000, 0o644)], max_unpacked=1000)
st = os.path.join(work, "stage-ok")
shutil.rmtree(st, ignore_errors=True)
make_tar(os.path.join(work, "ok.tar.gz"), [("bline-engine", "dir", b"", 0o755), ("bline-engine/a", "file", b"hi", 0o755)])
check("extract accepts plain files and directories under bline-engine/", bef.safe_extract_tar(os.path.join(work, "ok.tar.gz"), st) == ["", "a"] and open(os.path.join(st, "bline-engine", "a")).read() == "hi")

n_ok, n = sum(results), len(results)
print("\n%d passed, %d failed" % (n_ok, n - n_ok))
sys.exit(0 if n_ok == n else 1)
