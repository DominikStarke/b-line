#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#
# bline-engine-fetch.py - check host compatibility for the pinned prebuilt B-Line engine, then download it
# with resume, verify it twice and install it atomically. Python 3 standard library only.
#
#   python3 -I scripts/bline-engine-fetch.py check-compat [--manifest F] [--repo DIR] [--neo-dir DIR] [--neo-version V]
#          [--oneapi-version V] [--lenient-versions] [--json]
#       -> 0 compatible, 3 incompatible (JSON {"compatible": false, "reasons": [...], "warnings": [...]}),
#          1 manifest error (missing file, bad JSON, a PLACEHOLDER, an unknown schema_version).
#   python3 -I scripts/bline-engine-fetch.py fetch [--manifest F] --dest-build DIR [--cache-dir DIR]
#          [--url-override URL] [--max-bytes N] [--dry-run] [--json]  -> 0 installed, 1 any error, existing dest-build
#          untouched.  --manifest defaults to $BLINE_ENGINE_MANIFEST or scripts/data/engine-release.json, --cache-dir
#          to $BLINE_HOME/cache.
#   python3 -I scripts/bline-engine-fetch.py validate [--manifest F] [--allow-placeholder]  -> 0 well formed, 1 not.
#
# Safety: the URL must be https:// (a redirect to anything else is refused); file:// and http://127.0.0.1 work only
# with the explicit test flag --test-allow-insecure, which install.sh never passes. The download is capped (the
# manifest size, and never above --max-bytes, default 1 GiB), the tarball name must be a plain bline-engine-*.tar.gz
# file name, and the unpacked size is capped too (a compression bomb is refused).
#
# check_compat() compares the manifest's target{} and requirements{} against detect_host(). BLINE_ARCH,
# BLINE_KERNEL, BLINE_GLIBC, BLINE_OS_RELEASE, BLINE_SYSFS and BLINE_NEO_VERSION override what the host
# reports, so a machine that does not exist can be described for a test. A distro other than the built one
# is only a warning when glibc is new enough. The git-divergence check is soft and runs only when the
# pinned git_commit exists in the local repo; otherwise the warning is "source divergence unknown".
#
# fetch() downloads to <cache>/<name>.part with a Range request (206 appends, 200 restarts, 416 keeps the
# .part only if its sha256 matches), RETRIES tries on transient errors, progress goes to stderr. The tree is
# unpacked by safe_extract_tar() (plain files and dirs under bline-engine/ only), verified against the
# outer files[] AND the inner manifest.json + SHA256SUMS, then moved into place with os.replace().
import argparse
import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request

TOP, PREBUILT, SCHEMA, RETRIES, CHUNK = "bline-engine", ".bline-prebuilt.json", 1, 3, 262144
MAX_TARBALL = 1 << 30            # download cap, bytes (a real engine tarball is far below this)
MAX_UNPACKED = 4 << 30           # cap on what the tarball may unpack to
NAME_RE = re.compile(r"\Abline-engine-[A-Za-z0-9][A-Za-z0-9._+-]{0,120}\.tar\.gz\Z")
MODES = ("0755", "0644")
SRC = ["src", "include", "tools", "CMakeLists.txt", "cmake"]
HEX64 = re.compile(r"\A[0-9a-f]{64}\Z")


class FetchError(Exception):
    """Anything that stops this tool without a compatibility verdict: exit 1."""


def parse_version(text):
    # '26.44.40734.8' -> (26, 44, 40734, 8); digits stop at the first non-numeric part, so '2.39-0u8' -> (2, 39).
    parts = []
    for chunk in str(text).strip().split("."):
        if not chunk.isdigit():
            break
        parts.append(int(chunk))
    return tuple(parts) or None


def read_file(path, limit=64):
    # First line of a small file, stripped and capped; None when it is missing or unreadable.
    try:
        with open(path, errors="replace") as fh:
            return fh.readline().strip()[:limit]
    except OSError:
        return None


def glibc_version():
    # This machine's glibc as 'MAJOR.MINOR' from ldd --version, else os.confstr; None if neither answers.
    try:
        p = subprocess.run(["ldd", "--version"], capture_output=True, text=True, timeout=15)
        nums = re.findall(r"\d+\.\d+", (p.stdout or p.stderr or "").split("\n")[0])
        if nums:
            return nums[-1]
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        c = (os.confstr("CS_GNU_LIBC_VERSION") or "").split()
        return c[-1] if len(c) > 1 else None
    except (OSError, ValueError):
        return None


def detect_host(neo_dir=None):
    # What this machine is; the BLINE_* environment overrides anything, so tests can describe a fake machine.
    try:
        txt = open(os.environ.get("BLINE_OS_RELEASE", "/etc/os-release"), errors="replace").read()
        kv = dict(re.findall(r"(?m)^([A-Z_]+)=(.*)$", txt.replace('"', "").replace("'", "")))
    except OSError:
        kv = {}
    neo = os.environ.get("BLINE_NEO_VERSION") or ""
    neo_dir = neo_dir or os.environ.get("NEO_DIR") or ""
    for f in () if neo or not neo_dir else ("version", "NEO_VERSION", "etc/neo_version.txt"):
        if (v := read_file(os.path.join(neo_dir, f), 32)) and v[:1].isdigit():
            neo = v.split()[0]
            break
    if not neo and neo_dir:   # the installer unpacks the driver into a folder named neo-<version>
        mt = re.search(r"(\d+\.\d+\.\d+(?:\.\d+)?)\Z", os.path.basename(os.path.normpath(neo_dir)))
        neo = mt.group(1) if mt else ""
    oneapi = os.environ.get("BLINE_ONEAPI_VERSION") or ""
    if not oneapi:   # oneAPI installs as <root>/<year.minor>; take the newest folder
        root = os.environ.get("ONEAPI_ROOT") or "/opt/intel/oneapi"
        try:
            vers = sorted((parse_version(d) for d in os.listdir(root) if re.match(r"\A\d{4}\.\d+\Z", d)), reverse=True)
            oneapi = ".".join(map(str, vers[0])) if vers else ""
        except OSError:
            pass
    return {"arch": os.environ.get("BLINE_ARCH") or platform.machine(), "os": platform.system().lower(),
            "kernel": os.environ.get("BLINE_KERNEL") or platform.release(),
            "glibc": os.environ.get("BLINE_GLIBC") or glibc_version(),
            "os_id": (kv.get("ID") or "").lower(), "os_version": (kv.get("VERSION_ID") or "").strip(),
            "sysfs": os.environ.get("BLINE_SYSFS", "/sys"), "neo_version": neo or None, "oneapi_version": oneapi or None}


def valid_relpath(p):
    # a plain relative file name inside the release: no absolute path, no '..', no backslash, no drive letter, no NUL
    return (isinstance(p, str) and p != "" and not p.startswith("/") and "\\" not in p and "\0" not in p
            and not re.match(r"\A[A-Za-z]:", p) and all(x not in ("", ".", "..") for x in p.split("/")))


def validate_manifest(m, allow_placeholder=False):
    """Every problem with a release manifest (an empty list = well formed). Shape and 64-hex sha256 on every
    hash field; with allow_placeholder the not-yet-published pin (release_tag PLACEHOLDER, or a git_describe that
    says the build was never published) is checked for shape only."""
    if not isinstance(m, dict):
        return ["the manifest is not a JSON object"]
    errs = []
    if m.get("schema_version") != SCHEMA:
        errs.append("schema_version is %r, this tool understands %d" % (m.get("schema_version"), SCHEMA))
    if m.get("release_tag") == "PLACEHOLDER" and not allow_placeholder:
        errs.append("release_tag is PLACEHOLDER: the pinned release is not published yet")
    gd = str(m.get("git_describe") or "")
    if "not-published" in gd.lower() and not allow_placeholder:
        errs.append("git_describe contains 'not-published': the pinned release is not published yet")
    for sec in ("target", "requirements", "toolchain", "tarball"):
        if not isinstance(m.get(sec), dict):
            errs.append("section %s is missing or not an object" % sec)
    tb = m.get("tarball") if isinstance(m.get("tarball"), dict) else {}
    if not NAME_RE.match(str(tb.get("name", ""))):
        errs.append("tarball.name %r is not a plain bline-engine-*.tar.gz file name" % tb.get("name"))
    if not HEX64.match(str(tb.get("sha256", ""))):
        errs.append("tarball.sha256 is not 64 lowercase hex characters")
    if isinstance(tb.get("size"), bool) or not isinstance(tb.get("size"), int) or tb.get("size") < 0:
        errs.append("tarball.size is not a non-negative integer")
    if not isinstance(tb.get("url"), str) or not tb.get("url"):
        errs.append("tarball.url is missing")
    if m.get("release_tag") != "PLACEHOLDER" and isinstance(tb.get("url"), str) and not tb["url"].startswith("https://"):
        errs.append("tarball.url must be https://")
    d = (m.get("toolchain") or {}).get("deps_lock_sha256") if isinstance(m.get("toolchain"), dict) else None
    if not HEX64.match(str(d)):
        errs.append("toolchain.deps_lock_sha256 is not 64 lowercase hex characters")
    files = m.get("files")
    if not isinstance(files, list) or not files:
        return errs + ["files[] must be a non-empty list"]
    seen = set()
    for i, f in enumerate(files):
        if not isinstance(f, dict) or sorted(f) != ["mode", "path", "sha256", "size"]:
            errs.append("files[%d] must have exactly path, sha256, size, mode" % i)
            continue
        if not valid_relpath(f["path"]) or f["path"] in ("manifest.json", "SHA256SUMS"):
            errs.append("files[%d].path %r is not a plain file path (manifest.json and SHA256SUMS are not listed)" % (i, f["path"]))
        if f["path"] in seen:
            errs.append("files[%d].path %r is listed twice" % (i, f["path"]))
        seen.add(f["path"])
        if not HEX64.match(str(f["sha256"])):
            errs.append("files[%d] (%s) sha256 is not 64 lowercase hex characters" % (i, f["path"]))
        if isinstance(f["size"], bool) or not isinstance(f["size"], int) or f["size"] < 0:
            errs.append("files[%d] (%s) size is not a non-negative integer" % (i, f["path"]))
        if f["mode"] not in MODES:
            errs.append("files[%d] (%s) mode must be 0755 or 0644" % (i, f["path"]))
    return errs


def load_manifest(path, allow_placeholder=False):
    # -> (manifest, warnings). Missing file, bad JSON, a PLACEHOLDER, an unknown schema_version or any malformed
    # field (a sha256 that is not 64 hex, a bad file name or path) is an error.
    try:
        with open(path, errors="replace") as fh:
            m = json.load(fh)
    except (OSError, ValueError) as e:
        raise FetchError("cannot read manifest %s: %s" % (path, e))
    errs = validate_manifest(m, allow_placeholder)
    if errs:
        raise FetchError("manifest %s is not valid:\n  %s" % (path, "\n  ".join(errs)))
    warns = []
    if m.get("product") != TOP:
        warns.append("manifest product is %r, not %r" % (m.get("product"), TOP))
    if "B-Line, built on Niluthon's Xenithium" not in str(m.get("credit", "")):
        warns.append("manifest carries no B-Line credit string")
    return m, warns


def check_compat(m, repo=None, neo_dir=None, neo_version=None, oneapi_version=None, strict_versions=False):
    # -> (compatible, reasons, warnings, host). A reason blocks the prebuilt engine (exit 3); a warning does not.
    t, r, h = m.get("target") or {}, m.get("requirements") or {}, detect_host(neo_dir)
    h["neo_version"] = neo_version or h["neo_version"]
    h["oneapi_version"] = oneapi_version or h["oneapi_version"]
    reasons, warnings = [], []
    for label, have, want in (("cpu", h["arch"], t.get("arch")), ("operating system", h["os"], t.get("os"))):
        if want and have != want:
            reasons.append("%s is %s, the engine is built for %s" % (label, have, want))
    for label, have, want in (("kernel", h["kernel"], r.get("kernel_min")), ("glibc", h["glibc"], r.get("glibc_min"))):
        hv, wv = parse_version(have), parse_version(want)
        if wv and (not hv or (hv + (0,) * 8)[:8] < (wv + (0,) * 8)[:8]):
            reasons.append("%s %s is older than the required %s" % (label, have or "unknown", want))
    if (r.get("os_id"), r.get("os_version")) != (h["os_id"], h["os_version"]):
        warnings.append("this distro is %s %s, not the %s %s the engine is built on: only glibc is checked here"
                        % (h["os_id"] or "?", h["os_version"] or "?", r.get("os_id", "?"), r.get("os_version", "?")))
    ids = [str(i).lower().removeprefix("0x") for i in (t.get("pci_ids") or [])]
    if ids:
        trees = [d for d in (os.path.join(h["sysfs"], "bus", "pci", "devices"), h["sysfs"]) if os.path.isdir(d)]
        dev = next((d for d in trees if any(read_file(os.path.join(d, x, "device"), 32) for x in os.listdir(d))), None)
        if dev is None:
            warnings.append("gpu presence unknown (%s has no PCI device tree)" % h["sysfs"])
        else:
            seen = {v.lower().removeprefix("0x") for d in os.listdir(dev) if (v := read_file(os.path.join(dev, d, "device"), 32))}
            if not set(ids) & seen:
                reasons.append("no GPU with device id %s under %s" % (" or ".join(ids), dev))
    # The two version gates: the compute runtime (NEO) and oneAPI the engine was built against. A mismatch blocks the
    # prebuilt engine; an unknown version blocks it too under strict_versions (what install.sh asks for), else warns.
    for label, have, want, depth in (("oneAPI NEO compute runtime", h["neo_version"], r.get("compute_runtime"), 2),
                                     ("oneAPI", h["oneapi_version"], r.get("oneapi_runtime"), 2)):
        if not want:
            continue
        hv = parse_version(have) if have else None
        if hv is None:
            (reasons if strict_versions else warnings).append(
                "%s version %s; the engine is built against %s" % (label, "is not known" if not have else "%r is not a version number" % have, want))
        elif hv[:depth] != parse_version(want)[:depth]:
            reasons.append("%s %s does not match the %s the engine is built against" % (label, have, want))
    # Soft check only: git diff --quiet exits 1 when the tree differs from the commit, 128 when the commit is not here.
    c, rc = str(m.get("git_commit", "")), None
    if repo and c and "PLACEHOLDER" not in c:
        try:
            rc = subprocess.run(["git", "-C", repo, "diff", "--quiet", c, "--"] + SRC, capture_output=True).returncode
        except OSError:
            rc = 128
    if rc in (None, 128):
        warnings.append("source divergence unknown")
    elif rc != 0:
        warnings.append("local source differs from the pinned commit %s" % c[:12])
    return not reasons, reasons, warnings, h


def sha256_of(path):
    # sha256 hexdigest of a file, read in CHUNK-sized pieces.
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for blk in iter(lambda: fh.read(CHUNK), b""):
            h.update(blk)
    return h.hexdigest()


def verify_sha256(path, want):
    # -> (ok, actual hexdigest) of a file compared case-insensitively with the expected sha256.
    got = sha256_of(path)
    return got == str(want).lower(), got


INSECURE_OK = False   # set by --test-allow-insecure only: file:// and http://127.0.0.1 for the host tests


def check_url(url):
    # https only. The tests may allow file:// and a plain http://127.0.0.1 server, never anything else.
    u = urllib.parse.urlsplit(str(url))
    if u.scheme == "https" and u.hostname:
        return url
    if INSECURE_OK and (u.scheme == "file" or (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost"))):
        return url
    raise FetchError("refusing %r: the engine download must be https://" % (url if len(str(url)) < 200 else str(url)[:200]))


class HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    # a redirect may only lead to another https URL (the request headers carry no secret, but a downgrade is refused)
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(urllib.parse.urljoin(req.full_url, newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(req, timeout=30):
    return urllib.request.build_opener(HttpsOnlyRedirects).open(req, timeout=timeout)


def download_with_resume(url, part, want_sha, total_hint=None, max_bytes=MAX_TARBALL):
    # Fetch url into <part>, resuming with Range: 206 appends, 200 restarts, a 416 keeps the .part only if its
    # sha256 matches and deletes it otherwise. RETRIES tries on transient errors; progress goes to stderr.
    check_url(url)
    name, last = os.path.basename(part), "no attempt made"
    total = total_hint if isinstance(total_hint, int) else 0
    cap = min(max_bytes, total) if total else max_bytes   # never accept more than the manifest says (or the cap)
    if os.path.isfile(part) and os.path.getsize(part) > cap:
        os.remove(part)
    for attempt in range(1, RETRIES + 1):
        off = os.path.getsize(part) if os.path.isfile(part) else 0
        req = urllib.request.Request(url, headers={"User-Agent": "bline-engine-fetch/1.0"})
        if off:
            req.add_header("Range", "bytes=%d-" % off)
        t0, done = time.time(), off
        try:
            with open_url(req) as resp, open(part, "ab" if resp.getcode() == 206 else "wb") as out:
                done = off if resp.getcode() == 206 else 0
                size = max(done + int(resp.headers.get("Content-Length") or 0), total)
                if size > cap:
                    raise FetchError("the server announces %d bytes; the cap for this download is %d" % (size, cap))
                while blk := resp.read(CHUNK):
                    out.write(blk)
                    done += len(blk)
                    if done > cap:
                        raise FetchError("more than %d bytes arrived; the cap for this download is %d" % (cap, cap))
                    if time.time() - t0 >= 0.5:
                        rate = done / max(time.time() - t0, 1e-9) / 1e6
                        sys.stderr.write("\r%s  %d/%s B  %.1f MB/s  eta %.0fs" % (name, done, size or "?", rate, (size - done) / max(rate, 1e-9) / 1e6))
                        sys.stderr.flush()
                        t0 = time.time()
            if size and done < size:
                raise FetchError("connection closed at %d of %d bytes" % (done, size))
            sys.stderr.write("\n")
            return part
        except urllib.error.HTTPError as e:
            if e.code == 416 and os.path.isfile(part):
                if verify_sha256(part, want_sha)[0]:
                    sys.stderr.write("\n%s  already complete and correct\n" % name)
                    return part
                os.remove(part)
                last = "416 and the .part is not the expected file"
            else:
                last = "HTTP %s %s" % (e.code, e.reason)
                if e.code in (400, 401, 403, 404):
                    # terminal status: report it on its attempt line, then stop instead of pretending to retry
                    sys.stderr.write("\n%s: attempt %d/%d failed: %s\n" % (name, attempt, RETRIES, last))
                    raise FetchError("download of %s failed: %s" % (url, last))
        except FetchError as e:
            if "cap for this download" in str(e) or "must be https" in str(e):
                if os.path.isfile(part):
                    os.remove(part)
                raise
            last = str(e)
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            last = str(e) or e.__class__.__name__
        sys.stderr.write("\n%s: attempt %d/%d failed: %s\n" % (name, attempt, RETRIES, last))
        if attempt < RETRIES:
            time.sleep(0.5 * attempt)
    raise FetchError("download of %s failed after %d tries: %s" % (url, RETRIES, last))


def safe_extract_tar(tar_path, stage, max_unpacked=MAX_UNPACKED):
    # Unpack under <stage> as plain files and directories only: no absolute path, no '..', no symlink, hardlink,
    # device or FIFO, no setuid/setgid/sticky bit, nothing outside bline-engine/. -> paths relative to that top dir.
    written, total = [], 0
    with tarfile.open(tar_path, "r:*") as tf:
        members = tf.getmembers()
        total = sum(x.size for x in members if x.isfile())
        if total > max_unpacked:
            raise FetchError("the tarball would unpack to %d bytes; the cap is %d" % (total, max_unpacked))
        for mem in members:
            parts = [p for p in mem.name.split("/") if p not in (".", "")]
            if mem.name.startswith("/") or not parts or ".." in parts or parts[0] != TOP:
                raise FetchError("tar member %r is not a path inside %s/" % (mem.name, TOP))
            if mem.issym() or mem.islnk() or not (mem.isdir() or mem.isfile()) or mem.mode & 0o7000:
                raise FetchError("tar member %r is not a plain file or directory without setuid/setgid/sticky bits"
                                 " (type %r, mode %04o)" % (mem.name, mem.type, mem.mode & 0o7777))
            target = os.path.join(stage, *parts)
            if mem.isdir():
                os.makedirs(target, exist_ok=True)
            else:
                os.makedirs(os.path.dirname(target), exist_ok=True)  # a tar with no directory member for it
                src = tf.extractfile(mem)
                if src is None:
                    raise FetchError("tar member %r has no content" % mem.name)
                with src, open(target, "wb") as out:
                    left = mem.size
                    while left > 0 and (blk := src.read(min(CHUNK, left))):
                        out.write(blk)
                        left -= len(blk)
                os.chmod(target, mem.mode & 0o755)
            written.append("/".join(parts[1:]))
    return written


def verify_release(engine_dir, m):
    # Disk against BOTH the outer manifest's files[] and the inner manifest.json + SHA256SUMS.
    # -> [] when it is that release, otherwise one line per problem.
    problems, want = [], {}
    for e in m.get("files") or []:
        parts = [p for p in str(e.get("path", "")).split("/") if p not in (".", "")]
        if not parts or ".." in parts:
            problems.append("manifest entry has a bad path: %r" % (e.get("path"),))
        else:
            want["/".join(parts)] = str(e.get("sha256", "")).lower()
    disk = {os.path.relpath(os.path.join(rt, f), engine_dir).replace(os.sep, "/"): sha256_of(os.path.join(rt, f))
            for rt, _, fs in os.walk(engine_dir) for f in fs}
    for rel in sorted(set(disk) - set(want) - {"manifest.json", "SHA256SUMS"}):
        problems.append("unexpected extra file in the release: %s" % rel)
    for rel in sorted(set(want) - set(disk)):
        problems.append("listed in the release manifest but missing from the tarball: %s" % rel)
    for rel in sorted(set(want) & set(disk)):
        if not HEX64.match(want[rel]):
            problems.append("manifest entry %s has no valid sha256" % rel)
        elif want[rel] != disk[rel]:
            problems.append("sha256 mismatch for %s" % rel)
    try:
        with open(os.path.join(engine_dir, "manifest.json"), errors="replace") as fh:
            inner = json.load(fh)
        sums = dict(reversed(p) for p in
                    re.findall(r"(?m)^([0-9a-f]{64}) [ *](.+)$", open(os.path.join(engine_dir, "SHA256SUMS"), errors="replace").read()))
    except (OSError, ValueError) as e:
        problems.append("an inner manifest of the release is unreadable: %s" % e)
        inner, sums = None, {}
    if inner is not None and {k: v for k, v in m.items() if k != "tarball"} != inner:
        problems.append("the inner manifest.json is not the outer manifest minus its tarball block")
    for name, sha in sorted(sums.items()):
        if name not in disk:
            problems.append("the inner SHA256SUMS names a file that is not in the release: %s" % name)
        elif disk[name] != sha:
            problems.append("sha256 mismatch against the inner SHA256SUMS for %s" % name)
        elif name not in want and name != "manifest.json":  # the spec has SHA256SUMS cover manifest.json too
            problems.append("in the inner SHA256SUMS but not in the release manifest: %s" % name)
    for rel in sorted(set(want) - set(sums)):
        problems.append("not covered by the inner SHA256SUMS: %s" % rel)
    return problems


def clear_dir(path, parent):
    # Remove a work folder this tool owns, but never through a link: a planted symlink at that name must stop us,
    # not be skipped (rmtree ignores it) and then written through.
    if os.path.islink(path):
        raise FetchError("%s is a symbolic link: refusing to use it (remove it yourself if it is yours)" % path)
    real_parent = os.path.realpath(parent)
    if not os.path.realpath(path).startswith(real_parent + os.sep):
        raise FetchError("%s is not inside %s: refusing" % (path, real_parent))
    if os.path.lexists(path):
        shutil.rmtree(path)


def atomic_install(staged, dest_build, meta):
    # Move the verified tree into <dest-build> with os.replace, keeping the previous build until the swap works,
    # then write .bline-prebuilt.json inside it so the install says what it is and where it came from.
    dest, old = os.path.abspath(dest_build), os.path.abspath(dest_build) + ".old"
    clear_dir(old, os.path.dirname(dest))
    if os.path.isdir(dest):
        os.rename(dest, old)
    try:
        os.replace(staged, dest)
    except OSError as e:
        if os.path.isdir(old):
            os.rename(old, dest)
        raise FetchError("could not move the verified tree into %s (%s); the previous build is still there" % (dest, e))
    shutil.rmtree(old, ignore_errors=True)   # old was checked above and is ours
    with open(os.path.join(dest, PREBUILT), "w") as fh:
        json.dump(meta, fh, sort_keys=True, indent=2)
        fh.write("\n")
    return dest


def default_manifest():
    here = os.path.dirname(os.path.abspath(__file__))
    return os.environ.get("BLINE_ENGINE_MANIFEST") or os.path.join(here, "data", "engine-release.json")


def default_cache():
    return os.path.join(os.environ.get("BLINE_HOME") or os.path.expanduser("~/.local/share/bline"), "cache")


def cmd_validate(a):
    """validate: is the manifest well formed (every sha256 64 hex, safe names) -> 0 yes, 1 no."""
    load_manifest(a.manifest or default_manifest(), allow_placeholder=a.allow_placeholder)
    print("manifest ok: %s" % (a.manifest or default_manifest()))
    return 0


def cmd_check(a):
    """check-compat: can this host run the pinned engine -> 0 yes, 3 no, 1 manifest error."""
    m, warns = load_manifest(a.manifest or default_manifest())
    repo = a.repo or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ok, reasons, warnings, h = check_compat(m, repo, a.neo_dir, a.neo_version, a.oneapi_version, not a.lenient_versions)
    for w in warns + warnings:
        print("warning: %s" % w)
    if ok:
        print("compatible: this host can run the prebuilt B-Line engine %s" % m.get("release_tag"))
        if a.json:
            print(json.dumps({"compatible": True, "release_tag": m.get("release_tag"), "warnings": warns + warnings, "host": h}, sort_keys=True))
        return 0
    for w in reasons:
        print("incompatible: %s" % w)
    print(json.dumps({"compatible": False, "reasons": reasons, "warnings": warns + warnings}, sort_keys=True))
    return 3


def cmd_fetch(a):
    """fetch: download with resume, verify twice, extract safely, install atomically -> 0 installed, 1 any error."""
    manifest = a.manifest or default_manifest()
    cache_dir = a.cache_dir or default_cache()
    m, _ = load_manifest(manifest)
    tb = m.get("tarball") or {}
    url = check_url(a.url_override or os.environ.get("BLINE_ENGINE_URL") or str(tb.get("url", "")))
    name, want = str(tb["name"]), str(tb["sha256"])
    cap = a.max_bytes or MAX_TARBALL
    if tb["size"] > cap:
        raise FetchError("the manifest says the tarball is %d bytes; the cap is %d" % (tb["size"], cap))
    part = os.path.join(cache_dir, name + ".part")
    if a.dry_run:
        print("would fetch %s\n  into %s, resuming a partial download\n  verify sha256 %s\n  then extract and replace %s" % (url, part, want, a.dest_build))
        return 0
    os.makedirs(cache_dir, exist_ok=True)
    parent = os.path.dirname(os.path.abspath(a.dest_build)) or "."
    os.makedirs(parent, exist_ok=True)
    download_with_resume(url, part, want, tb.get("size"), cap)
    if os.path.getsize(part) != tb["size"]:
        # the size is measured before the .part is deleted, so the message below names the real byte count, not -1
        actual_size = os.path.getsize(part)
        os.remove(part)
        raise FetchError("the tarball is %d bytes, the manifest says %d; the .part was deleted and %s is untouched" % (actual_size, tb["size"], a.dest_build))
    ok, got = verify_sha256(part, want)
    if not ok:
        os.remove(part)
        raise FetchError("tarball sha256 mismatch: expected %s, got %s; the .part was deleted and %s is untouched" % (want, got, a.dest_build))
    tar = os.path.join(cache_dir, name)
    os.replace(part, tar)
    stage = os.path.abspath(a.dest_build) + ".part"  # same filesystem as dest-build, so os.replace cannot cross devices
    clear_dir(stage, parent)
    try:
        safe_extract_tar(tar, stage)
        problems = verify_release(os.path.join(stage, TOP), m)
        if problems:
            raise FetchError("release verification failed:\n  " + "\n  ".join(problems))
        atomic_install(os.path.join(stage, TOP), a.dest_build,
                       {"schema_version": SCHEMA, "product": m.get("product", TOP), "release_tag": m.get("release_tag"),
                        "git_commit": m.get("git_commit"), "credit": m.get("credit", ""), "source_url": url,
                        "tarball": {"name": name, "sha256": want},
                        "installed_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    print("installed %s -> %s (%s, sha256 %s)" % (m.get("release_tag"), a.dest_build, name, want))
    if a.json:
        print(json.dumps({"installed": True, "dest_build": os.path.abspath(a.dest_build), "release_tag": m.get("release_tag")}, sort_keys=True))
    return 0


def main(argv=None):
    global INSECURE_OK
    ap = argparse.ArgumentParser(prog="bline-engine-fetch.py", description="Check, fetch, verify and install the pinned prebuilt B-Line engine.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    # Each subcommand's options: a trailing '!' means required, a trailing '?' means a flag.
    for name, func, opts in (("check-compat", cmd_check, "manifest repo neo-dir neo-version oneapi-version lenient-versions? json?"),
                             ("fetch", cmd_fetch, "manifest dest-build! cache-dir url-override max-bytes:int dry-run? json? test-allow-insecure?"),
                             ("validate", cmd_validate, "manifest allow-placeholder?")):
        p = sub.add_parser(name, help=func.__doc__)
        for o in opts.split():
            kw = {"action": "store_true"} if o.endswith("?") else {"type": int} if o.endswith(":int") else {}
            p.add_argument("--" + o.rstrip("!?").replace(":int", ""), required=o.endswith("!"), **kw)
        p.set_defaults(func=func)
    a = ap.parse_args(argv)
    INSECURE_OK = bool(getattr(a, "test_allow_insecure", False))
    try:
        return a.func(a)
    except FetchError as e:
        sys.stderr.write("bline-engine-fetch: %s\n" % e)
        return 1
    except OSError as e:   # a full disk, a read-only folder, a bad cache path: a message, not a traceback
        sys.stderr.write("bline-engine-fetch: %s\n" % (e.strerror and "%s: %s" % (e.filename or "file error", e.strerror) or e))
        return 1


if __name__ == "__main__":
    sys.exit(main())
