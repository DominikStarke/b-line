#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#
# bline-fetch.py - download B-Line model files with progress and ETA, resume, mirror fallback and a sha256 check of
# every file, and reuse model files that are already on this machine. Python 3 standard library only; run it as
#   python3 -I scripts/bline-fetch.py COMMAND ...
#
#   download      --target ID --dest DIR [--data-dir D] [--mirror NAME] [--allow-opt-in-mirrors] [--url-template T]...
#                 Fetch every file of the target's sha256 list into DIR, one file at a time. A stopped run resumes
#                 (<file>.part, HTTP Range). Each file is checked against its sha256 before it gets its real name; a
#                 wrong file, a git-LFS pointer instead of the weights, or a dead mirror moves on to the next mirror.
#   import-local  --target ID --dest DIR --scan DIR... [--sizes-file F] [--mode auto|copy|link]
#                 Look through folders you already have (any file name; a Hugging Face cache blobs/ folder works) for
#                 files whose content is in the target's list, and place them in DIR. SIZE PRE-FILTER, MANDATORY: a
#                 candidate is only read and hashed when its size is the size of a file still missing, so a disk of
#                 other files costs a stat() each, not a read. Without a sizes list the command refuses to run.
#   make-sizes    --target ID --dir D [--out F]     write the sizes list (<manifest>.sizes) from a verified copy of the model
#
# Exit codes: 0 everything is in place | 1 a download or file operation failed | 2 bad arguments, unsafe manifest or
# no sizes list | 3 import-local found only part of the files (the missing ones are listed).
#
# Safety: https only (the host tests may add http://127.0.0.1 with --test-allow-insecure); a redirect to another host
# never carries the token; the token comes from the environment variable named in mirrors.json and is never printed;
# every path from a manifest is checked (no absolute path, no "..", no link on the way) before anything is written.
import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_PARTIAL = 0, 1, 2, 3
HEX64 = re.compile(r"\A[0-9a-f]{64}\Z")
GIT_BLOB_PREFIX = "git-blob:"
GIT_BLOB_LINE = re.compile(r"\A#\s*blob[ \t]+([0-9a-fA-F]{40})[ \t]+(.+?)\s*\Z")
LFS_MAGIC = b"version https://git-lfs.github.com/spec/v1"
LFS_MAX = 1024          # a git-LFS pointer file is about 130 bytes
CHUNK = 1 << 20
CAP_OTHER = 1 << 30          # a file with no known size that is not a weight: at most 1 GiB
CAP_WEIGHT = 64 << 30        # a weight shard with no known size: at most 64 GiB
WEIGHT_EXT = (".safetensors", ".gguf", ".bin", ".pt", ".pth")
INSECURE_OK = False     # --test-allow-insecure: http://127.0.0.1 for the host tests


class FetchError(Exception):
    pass


class UsageError(FetchError):
    pass


# ---------------------------------------------------------------------------------------------------- manifests
def validate_relpath(rel):
    if (not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel or "\0" in rel
            or re.match(r"\A[A-Za-z]:", rel) or any(p in ("", ".", "..") for p in rel.split("/"))):
        raise UsageError("unsafe path in the checksum list: %r" % (rel,))
    return rel


def load_manifest(path):
    """sha256sum format ('<64 hex>  <path>') -> [(digest, relpath)]. One parser, one rule set: BOM and CRLF accepted,
    '*' binary marker accepted, '#' comments ignored except '# blob <40 hex git-sha1> <path>' (small non-LFS files in
    Hugging Face manifests, verified by git blob sha1). Anything else (a short hash, '..', a duplicate) is an error."""
    try:
        text = open(path, encoding="utf-8-sig", newline=None).read()
    except OSError as e:
        raise UsageError("cannot read the checksum list %s: %s" % (path, e))
    out, seen = [], set()
    for n, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            bm = GIT_BLOB_LINE.match(stripped)
            if not bm:
                continue
            rel = validate_relpath(bm.group(2))
            if rel in seen:
                raise UsageError("%s lists %s twice" % (path, rel))
            seen.add(rel)
            out.append((GIT_BLOB_PREFIX + bm.group(1).lower(), rel))
            continue
        m = re.match(r"\A([0-9a-fA-F]{64})[ \t]+\*?(.+?)\s*\Z", line)
        if not m:
            raise UsageError("%s line %d is not '<64 hex sha256>  <path>'" % (path, n))
        rel = validate_relpath(m.group(2))
        if rel in seen:
            raise UsageError("%s lists %s twice" % (path, rel))
        seen.add(rel)
        out.append((m.group(1).lower(), rel))
    if not out:
        raise UsageError("%s lists no files" % path)
    return out


def load_sizes(path):
    """'<bytes>  <path>' lines -> {path: bytes}; comments (#) and blanks ignored."""
    sizes = {}
    try:
        for n, line in enumerate(open(path, encoding="utf-8-sig").read().splitlines(), 1):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            m = re.match(r"\A(\d+)[ \t]+(.+?)\s*\Z", line)
            if not m:
                raise UsageError("%s line %d is not '<bytes>  <path>'" % (path, n))
            sizes[validate_relpath(m.group(2))] = int(m.group(1))
    except OSError as e:
        raise UsageError("cannot read the sizes list %s: %s" % (path, e))
    return sizes


def load_target(a):
    """-> dict(manifest=[(sha, rel)], sizes={rel: n}|None, mirrors=[...], sums_file=name|None, manifest_path=...)."""
    data = a.data_dir or os.environ.get("BLINE_DATA") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    meta = {}
    if a.target:
        try:
            doc = json.load(open(os.path.join(data, "mirrors.json")))
        except (OSError, ValueError) as e:
            raise UsageError("cannot read %s/mirrors.json: %s" % (data, e))
        meta = (doc.get("targets") or {}).get(a.target)
        if not isinstance(meta, dict):
            raise UsageError("unknown target %r (see %s/mirrors.json)" % (a.target, data))
    mpath = a.manifest or (os.path.join(data, meta["manifest"]) if meta.get("manifest") else None)
    if not mpath:
        raise UsageError("give --target or --manifest")
    spath = a.sizes_file or (mpath + ".sizes" if os.path.isfile(mpath + ".sizes") else None)
    return {"manifest": load_manifest(mpath), "manifest_path": mpath, "sizes": load_sizes(spath) if spath else None,
            "mirrors": meta.get("mirrors") or [], "sums_file": meta.get("sums_file")}


# ---------------------------------------------------------------------------------------------------- formatting
def fmt_bytes(n):
    n = float(n)
    for u in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or u == "TiB":
            return "%d B" % n if u == "B" else "%.1f %s" % (n, u)
        n /= 1024


def fmt_eta(sec):
    if sec is None or sec != sec or sec < 0 or sec > 99 * 3600:
        return "--"
    sec = int(sec + 0.5)
    return "%ds" % sec if sec < 60 else "%dm%02ds" % (sec // 60, sec % 60) if sec < 3600 else "%dh%02dm" % (sec // 3600, sec % 3600 // 60)


class Progress:
    """One status line per update on stderr: file, bytes, percent, speed, ETA of the file and of the whole job.
    On a terminal the line is rewritten; otherwise a new line every BLINE_FETCH_PROGRESS_SECS (default 5)."""

    def __init__(self, total, quiet=False):
        self.total, self.done0, self.quiet = total, 0, quiet
        self.t0 = time.time()
        self.tty = sys.stderr.isatty()
        self.every = float(os.environ.get("BLINE_FETCH_PROGRESS_SECS") or 5)
        self.last = 0.0
        self.session = 0     # bytes received this run (resumed bytes are not counted for the speed)

    def line(self, text, force=False):
        if self.quiet:
            return
        now = time.time()
        if not force and now - self.last < (0.1 if self.tty else self.every):
            return
        self.last = now
        sys.stderr.write(("\r\033[K" + text) if self.tty and not force else (text + "\n"))
        sys.stderr.flush()

    def update(self, idx, count, rel, have, size, base):
        el = max(time.time() - self.t0, 1e-6)
        rate = self.session / el
        left_file = (size - have) / rate if size and rate else None
        done_all = base + have
        left_all = (self.total - done_all) / rate if self.total and rate else None
        pct = "%3d%%" % (100 * have // size) if size else "  ?%"
        self.line("[%d/%d] %s  %s / %s  %s  %s/s  ETA %s  (all: %s of %s, ETA %s)" % (
            idx, count, rel, fmt_bytes(have), fmt_bytes(size) if size else "?", pct, fmt_bytes(rate), fmt_eta(left_file),
            fmt_bytes(done_all), fmt_bytes(self.total) if self.total else "?", fmt_eta(left_all)))


# ---------------------------------------------------------------------------------------------------- helpers
def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for blk in iter(lambda: fh.read(CHUNK), b""):
            h.update(blk)
    return h.hexdigest()


def git_blob_sha1_file(path):
    """Git blob object id ('blob <bytes>\\0<content>') for small non-LFS files listed via '# blob <sha1> <path>'."""
    size = os.path.getsize(path)
    h = hashlib.sha1()
    h.update(("blob %d\0" % size).encode("ascii"))
    with open(path, "rb") as fh:
        for blk in iter(lambda: fh.read(CHUNK), b""):
            h.update(blk)
    return h.hexdigest()


def digest_file(path, want):
    if want.startswith(GIT_BLOB_PREFIX):
        return GIT_BLOB_PREFIX + git_blob_sha1_file(path)
    return sha256_file(path)


def is_lfs_pointer(path):
    """True for a git-LFS pointer file (what a clone without git-lfs leaves where the weights should be)."""
    try:
        if os.path.getsize(path) > LFS_MAX:
            return False
        with open(path, "rb") as fh:
            return fh.read(len(LFS_MAGIC)) == LFS_MAGIC
    except OSError:
        return False


def safe_target(dest, rel):
    """dest/rel after the checks: inside dest, and none of the folders on the way is a link. Creates the folders."""
    root = os.path.realpath(dest)
    cur = root
    parts = rel.split("/")
    for p in parts[:-1]:
        cur = os.path.join(cur, p)
        if os.path.islink(cur):
            raise FetchError("%s is a link: refusing to write through it" % cur)
        os.makedirs(cur, exist_ok=True)
    final = os.path.join(root, *parts)
    if os.path.islink(final):
        raise FetchError("%s is a link: refusing to replace it" % final)
    if not os.path.realpath(final).startswith(root + os.sep):
        raise FetchError("%s is outside %s" % (final, root))
    return final


def check_url(url):
    u = urllib.parse.urlsplit(url)
    if u.scheme == "https" and u.hostname:
        return u
    if INSECURE_OK and u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost"):
        return u
    raise FetchError("refusing %s: model downloads must be https://" % (u.scheme + "://" + (u.hostname or "?")))


class NoLeakRedirects(urllib.request.HTTPRedirectHandler):
    """https only, and the Authorization header never follows a redirect to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = urllib.parse.urljoin(req.full_url, newurl)
        check_url(new)
        r = super().redirect_request(req, fp, code, msg, headers, newurl)
        if r is not None and urllib.parse.urlsplit(new).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            for h in ("Authorization", "Cookie"):
                r.headers.pop(h, None)
                r.unredirected_hdrs.pop(h, None)
        return r


def http_open(url, headers, timeout):
    check_url(url)
    req = urllib.request.Request(url, headers=dict(headers, **{"User-Agent": "bline-fetch/1"}))
    return urllib.request.build_opener(NoLeakRedirects).open(req, timeout=timeout)


def mirror_list(a, target):
    """The mirrors to try, in order: --url-template wins, else mirrors.json (opt-in mirrors only when asked)."""
    if a.url_template:
        return [{"name": "template%d" % i, "url_template": t, "rev": a.rev or "main", "auth_env": None}
                for i, t in enumerate(a.url_template, 1)]
    ms = [m for m in target["mirrors"] if a.allow_opt_in_mirrors or not m.get("opt_in") or a.mirror == m.get("name")]
    if a.mirror:
        ms = [m for m in ms if m.get("name") == a.mirror]
        if not ms:
            raise UsageError("no mirror called %r for this target" % a.mirror)
    if not ms:
        raise UsageError("no mirror to download from (mirrors.json lists none for this target)")
    return ms


# ---------------------------------------------------------------------------------------------------- download
def file_cap(rel, size, a):
    """The most bytes a file may have: its size when known, else --max-file-bytes, else 64 GiB for weights, 1 GiB for the rest."""
    if size:
        return size
    if a.max_file_bytes:
        return a.max_file_bytes
    return CAP_WEIGHT if rel.lower().endswith(WEIGHT_EXT) else CAP_OTHER


def fetch_from_mirror(mirror, rel, final, want_sha, size, a, prog, idx, count, base):
    """One mirror, up to a.retries tries with resume. -> None when final is in place, else the reason it failed."""
    url = mirror["url_template"].format(rev=mirror.get("rev") or "main", path=urllib.parse.quote(rel))
    host = urllib.parse.urlsplit(url).netloc
    token = os.environ.get(mirror.get("auth_env") or "") or ""
    part = final + ".part"
    cap = file_cap(rel, size, a)
    last = "no try made"
    for attempt in range(1, a.retries + 1):
        off = os.path.getsize(part) if os.path.isfile(part) else 0
        if size and off > size:
            os.remove(part)
            off = 0
        headers = {"Accept-Encoding": "identity"}
        if token and urllib.parse.urlsplit(url).scheme == "https":
            headers["Authorization"] = "Bearer " + token
        if off:
            headers["Range"] = "bytes=%d-" % off
        try:
            with http_open(url, headers, a.timeout) as resp:
                code = resp.getcode()
                if code == 206:
                    m = re.match(r"bytes (\d+)-", resp.headers.get("Content-Range") or "")
                    if not m or int(m.group(1)) != off:
                        raise FetchError("the server answered a Range request with the wrong range")
                    mode, have = "ab", off
                else:
                    mode, have = "wb", 0          # 200: the server ignored the range, start again
                expect = int(resp.headers.get("Content-Length") or 0)
                total_file = size or (have + expect if expect else 0)
                if have + expect > cap:
                    os.remove(part) if os.path.isfile(part) else None
                    return "the server announces %d bytes for %s; the cap for it is %d (--max-file-bytes)" % (have + expect, rel, cap)
                with open(part, mode) as out:
                    while True:
                        blk = resp.read(CHUNK)
                        if not blk:
                            break
                        out.write(blk)
                        have += len(blk)
                        if have > cap:
                            raise FetchError("more than %d bytes arrived for %s; its cap is %d" % (cap, rel, cap))
                        prog.session += len(blk)
                        prog.update(idx, count, rel, have, total_file, base)
                if expect and have - (off if mode == "ab" else 0) < expect:
                    raise FetchError("connection closed after %d of %d bytes" % (have, total_file))
        except urllib.error.HTTPError as e:
            if e.code == 416 and os.path.isfile(part):
                if digest_file(part, want_sha) == want_sha:
                    have = os.path.getsize(part)
                else:
                    os.remove(part)
                    last = "416 and the partial file was not the start of this file; starting again"
                    continue
            elif e.code in (400, 401, 403, 404, 410):
                return "HTTP %d %s from %s" % (e.code, e.reason, host)   # a retry cannot fix this: next mirror
            else:
                last = "HTTP %d %s from %s" % (e.code, e.reason, host)
                time.sleep(a.backoff * attempt)
                continue
        except (urllib.error.URLError, http.client.HTTPException, OSError, FetchError) as e:
            if isinstance(e, FetchError) and ("must be https" in str(e) or "its cap is" in str(e)):
                if os.path.isfile(part):
                    os.remove(part)
                return str(e)
            last = (str(getattr(e, "reason", "") or e) or e.__class__.__name__)
            time.sleep(a.backoff * attempt)
            continue
        # the whole file is in .part: what is it?
        if is_lfs_pointer(part):
            os.remove(part)
            return "%s is a git-LFS pointer, not the file itself (the mirror serves pointers; use another mirror)" % rel
        if size and os.path.getsize(part) != size:
            got_size = os.path.getsize(part)
            os.remove(part)
            return "%s is %d bytes, the sizes list says %d" % (rel, got_size, size)
        got = digest_file(part, want_sha)
        if got != want_sha:
            os.remove(part)
            kind = "git-blob sha1" if want_sha.startswith(GIT_BLOB_PREFIX) else "sha256"
            exp_short = want_sha[len(GIT_BLOB_PREFIX):][:12] if want_sha.startswith(GIT_BLOB_PREFIX) else want_sha[:12]
            got_short = got[len(GIT_BLOB_PREFIX):][:12] if got.startswith(GIT_BLOB_PREFIX) else got[:12]
            return "%s mismatch for %s from %s (expected %s..., got %s...); the bad copy was deleted" % (kind, rel, host, exp_short, got_short)
        os.replace(part, final)
        return None
    return "%s (after %d tries)" % (last, a.retries)


def file_ok(final, want_sha, size):
    """Is this file already there and right? A size that is not the expected one is answered without reading it."""
    if not os.path.isfile(final) or os.path.islink(final):
        return False
    if size is not None and os.path.getsize(final) != size:
        return False
    return not is_lfs_pointer(final) and digest_file(final, want_sha) == want_sha


def cmd_download(a):
    t = load_target(a)
    mirrors = mirror_list(a, t)
    entries = list(t["manifest"])
    allf = entries
    sizes = t["sizes"] or {}
    os.makedirs(a.dest, exist_ok=True)
    total = sum(sizes.get(r, 0) for _, r in allf)
    prog = Progress(total, a.quiet)
    done_bytes, failed = 0, []
    for i, (sha, rel) in enumerate(allf, 1):
        final = safe_target(a.dest, rel)
        size = sizes.get(rel)
        if file_ok(final, sha, size):
            done_bytes += size or os.path.getsize(final)
            prog.line("[%d/%d] %s  already there and correct" % (i, len(allf), rel), force=True)
            continue
        if os.path.exists(final):
            os.remove(final)        # a wrong or half-written file with the final name: fetch it again
        reasons = []
        for m in mirrors:
            err = fetch_from_mirror(m, rel, final, sha, size, a, prog, i, len(allf), done_bytes)
            if err is None:
                break
            reasons.append("%s: %s" % (m.get("name"), err))
            prog.line("[%d/%d] %s  %s; trying the next mirror" % (i, len(allf), rel, err), force=True)
        else:
            failed.append((rel, reasons))
            continue
        done_bytes += size or os.path.getsize(final)
        prog.line("[%d/%d] %s  done, %s ok" % (i, len(allf), rel, "git-blob" if sha.startswith(GIT_BLOB_PREFIX) else "sha256"), force=True)
    if t["sums_file"] and not failed:
        # the repo's own checksum list is this very list (the installer compares them): written here, not fetched
        sf = safe_target(a.dest, validate_relpath(t["sums_file"]))
        shutil.copyfile(t["manifest_path"], sf + ".part")
        os.replace(sf + ".part", sf)
    if failed:
        sys.stderr.write("bline-fetch: %d file(s) could not be fetched; run the same command again to resume:\n" % len(failed))
        for rel, rs in failed:
            sys.stderr.write("  %s\n" % rel)
            for r in rs:
                sys.stderr.write("      %s\n" % r)
        return EXIT_FAIL
    print("all %d files are in %s and match their sha256" % (len(allf), a.dest))
    return EXIT_OK


# ---------------------------------------------------------------------------------------------------- import-local
def place(src, final, want_sha, mode):
    """Put the verified content of src at final. link (a hard link: no extra disk, but one file with two names, so
    editing either changes both), copy (own bytes, verified while copying), auto (link on the same disk, else copy)."""
    if mode in ("auto", "link"):
        try:
            if os.path.lexists(final):
                os.remove(final)
            os.link(src, final)
            if digest_file(final, want_sha) != want_sha:   # the original changed between the check and the link
                os.remove(final)
                raise FetchError("%s changed while it was linked; not used" % src)
            return "linked"
        except OSError:
            if mode == "link" and not os.path.lexists(src):
                raise FetchError("%s is gone" % src)
            if mode == "link":
                raise FetchError("cannot link %s here (another disk?); use --mode copy" % src)
    part = final + ".part"
    if want_sha.startswith(GIT_BLOB_PREFIX):
        with open(src, "rb") as i, open(part, "wb") as o:
            for blk in iter(lambda: i.read(CHUNK), b""):
                o.write(blk)
        if digest_file(part, want_sha) != want_sha:
            os.remove(part)
            raise FetchError("%s changed while it was copied" % src)
    else:
        h = hashlib.sha256()
        with open(src, "rb") as i, open(part, "wb") as o:
            for blk in iter(lambda: i.read(CHUNK), b""):
                h.update(blk)
                o.write(blk)
        if h.hexdigest() != want_sha:
            os.remove(part)
            raise FetchError("%s changed while it was copied" % src)
    os.replace(part, final)
    return "copied"


def cmd_import_local(a):
    t = load_target(a)
    sizes = t["sizes"]
    if not sizes:
        raise UsageError("import-local needs the sizes list of the files (--sizes-file, or %s.sizes next to the checksum "
                         "list): the size pre-filter is mandatory, it is what keeps a big disk from being read in full. "
                         "Make one from a good copy with: bline-fetch.py make-sizes" % os.path.basename(t["manifest_path"]))
    pending, have = {}, 0
    os.makedirs(a.dest, exist_ok=True)
    for sha, rel in t["manifest"]:
        if rel not in sizes:
            raise UsageError("the sizes list has no size for %s" % rel)
        if file_ok(safe_target(a.dest, rel), sha, sizes[rel]):
            have += 1
        else:
            pending.setdefault(sizes[rel], []).append((sha, rel))
    want_n = sum(len(v) for v in pending.values())
    print("%d of %d files already in %s; looking for %d" % (have, len(t["manifest"]), a.dest, want_n))
    dest_real = os.path.realpath(a.dest)
    cands, lfs, seen, nfiles = [], [], set(), 0
    for root_arg in a.scan:
        for root, dirs, files in os.walk(root_arg):
            if os.path.realpath(root) == dest_real or os.path.realpath(root).startswith(dest_real + os.sep):
                dirs[:] = []
                continue
            for f in files:
                p = os.path.join(root, f)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                nfiles += 1
                if not os.path.isfile(p) or os.path.islink(p) or (st.st_dev, st.st_ino) in seen:
                    continue
                seen.add((st.st_dev, st.st_ino))
                if st.st_size <= LFS_MAX and is_lfs_pointer(p):
                    lfs.append(p)
                    continue
                if st.st_size in pending:          # THE SIZE PRE-FILTER: nothing else is ever opened
                    cands.append((p, st.st_size))
    print("scanned %d files: %d have the size of a missing file (only those are hashed), %d skipped by size"
          % (nfiles, len(cands), nfiles - len(cands) - len(lfs)))
    for p in lfs:
        print("skipped %s: a git-LFS pointer, not the weights (run 'git lfs pull' there)" % p)
    found = 0
    for p, size in cands:
        items = list(pending.get(size, []))
        if not items:
            continue
        got_sha = None
        got_blob = None
        for sha, rel in items:
            if sha.startswith(GIT_BLOB_PREFIX):
                if got_blob is None:
                    got_blob = GIT_BLOB_PREFIX + git_blob_sha1_file(p)
                got = got_blob
            else:
                if got_sha is None:
                    got_sha = sha256_file(p)
                got = got_sha
            if sha == got:
                how = place(p, safe_target(a.dest, rel), sha, a.mode)
                print("%s %s -> %s" % (how, p, rel))
                pending[size].remove((sha, rel))
                if not pending[size]:
                    del pending[size]
                found += 1
                break
    left = sorted(rel for v in pending.values() for _, rel in v)
    if a.mode != "copy" and found:
        print("note: files placed as links share their data with the original; keep the original or use --mode copy")
    if left:
        print("%d file(s) not found on this machine (download them with bline-fetch.py download):" % len(left))
        for rel in left:
            print("  " + rel)
        return EXIT_PARTIAL
    print("every file is in %s" % a.dest)
    return EXIT_OK


def cmd_make_sizes(a):
    t = load_target(a)
    lines = []
    for sha, rel in t["manifest"]:
        p = os.path.join(a.dir, *rel.split("/"))
        if not os.path.isfile(p) or digest_file(p, sha) != sha:
            raise FetchError("%s is missing or does not match its checksum: not writing a sizes list from a bad copy" % rel)
        lines.append("%d  %s" % (os.path.getsize(p), rel))
    out = a.out or t["manifest_path"] + ".sizes"
    with open(out, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    print("wrote %s (%d files)" % (out, len(lines)))
    return EXIT_OK


def main(argv=None):
    global INSECURE_OK
    ap = argparse.ArgumentParser(prog="bline-fetch.py", description="Download B-Line model files (resume, mirrors, sha256) and reuse files already on disk.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--target")
        p.add_argument("--manifest", help="a sha256sum-format list, instead of --target")
        p.add_argument("--sizes-file")
        p.add_argument("--data-dir", help="where mirrors.json and the lists are (default scripts/data or $BLINE_DATA)")
        p.add_argument("--test-allow-insecure", action="store_true", help=argparse.SUPPRESS)

    p = sub.add_parser("download", help="fetch every file of a target")
    common(p)
    p.add_argument("--dest", required=True)
    p.add_argument("--mirror")
    p.add_argument("--allow-opt-in-mirrors", action="store_true")
    p.add_argument("--url-template", action="append", help="replace mirrors.json: URL with {rev} and {path}")
    p.add_argument("--rev")
    p.add_argument("--max-file-bytes", type=int, help="cap for a file whose size is not in the sizes list (default 64 GiB for weights, 1 GiB for others)")
    p.add_argument("--retries", type=int, default=3)
    p.add_argument("--backoff", type=float, default=2.0)
    p.add_argument("--timeout", type=float, default=30.0)
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=cmd_download)
    p = sub.add_parser("import-local", help="reuse files that are already on this machine")
    common(p)
    p.add_argument("--dest", required=True)
    p.add_argument("--scan", action="append", required=True)
    p.add_argument("--mode", choices=("auto", "copy", "link"), default="auto")
    p.set_defaults(func=cmd_import_local)
    p = sub.add_parser("make-sizes", help="write the sizes list from a verified copy")
    common(p)
    p.add_argument("--dir", required=True)
    p.add_argument("--out")
    p.set_defaults(func=cmd_make_sizes)
    a = ap.parse_args(argv)
    INSECURE_OK = bool(a.test_allow_insecure)
    try:
        return a.func(a)
    except UsageError as e:
        sys.stderr.write("bline-fetch: %s\n" % e)
        return EXIT_USAGE
    except FetchError as e:
        sys.stderr.write("bline-fetch: %s\n" % e)
        return EXIT_FAIL
    except KeyboardInterrupt:
        sys.stderr.write("\nbline-fetch: stopped; run the same command again to resume\n")
        return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
