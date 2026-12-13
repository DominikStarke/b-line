#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
# Test support for test-install.sh: start a fake https server on 127.0.0.1 (throw-away certificate) that serves
#   --engine WORK        a real prebuilt-engine tarball made by scripts/b70/build-release.sh from fake artifacts, plus a
#                        corrupted copy under /bad/; writes WORK/pin.json (the manifest) and WORK/cert.pem
#   --model DIR --rev R  the files of a model folder under /R/<path> (what bline-fetch.py's url template asks for)
# then writes {"port": N, ...} to --info and serves until it is killed. Never run by the product.
import argparse
import json
import os
import shutil
import subprocess
import sys
import time

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fakeserver  # noqa: E402

REPO = os.path.normpath(os.path.join(HERE, "..", ".."))
ap = argparse.ArgumentParser()
ap.add_argument("--engine")
ap.add_argument("--model")
ap.add_argument("--rev", default="r1")
ap.add_argument("--extra", action="append", default=[], help="REV=DIR extra model tree to serve under /REV/<path>")
ap.add_argument("--work", required=True)
ap.add_argument("--info", required=True)
a = ap.parse_args()
os.makedirs(a.work, exist_ok=True)
cert, key = fakeserver.make_cert(a.work)
files, info = {}, {"cert": cert}
if a.engine:
    repo, bd, out = (os.path.join(a.work, x) for x in ("fxrepo", "fxbuild", "fxout"))
    for d in (repo, bd, out):
        shutil.rmtree(d, ignore_errors=True)
    os.makedirs(os.path.join(repo, "scripts", "b70"))
    os.makedirs(bd)
    shutil.copy(os.path.join(REPO, "scripts", "b70", "build-release.sh"), os.path.join(repo, "scripts", "b70"))
    for f in ("LICENSE", "NOTICE", ".gitignore"):
        shutil.copy(os.path.join(REPO, f), repo)
    env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null", SOURCE_DATE_EPOCH="1700000000")
    subprocess.run(["git", "-C", repo, "init", "-q"], check=True, env=env)
    subprocess.run(["git", "-C", repo, "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "x"], check=True, env=env)
    for n in ("xenithium-server", "xenithium-bake", "xenithium-inspect", "xenithium-probe", "xenithium-bench", "xenithium-render-tokens", "xenithium-launch"):
        open(os.path.join(bd, n), "w").write("#!/bin/sh\nexit 0\n")
        os.chmod(os.path.join(bd, n), 0o755)
    open(os.path.join(bd, "libxenithium_kernels_xl.so"), "wb").write(b"fake kernels" * 50)
    subprocess.run(["bash", os.path.join(repo, "scripts", "b70", "build-release.sh"), "--tag", "v0.2.0-fx.1", "--skip-build", "--skip-ldd",
                    "--build-dir", bd, "--out-dir", out, "--url-base", "https://127.0.0.1:1/dl"], check=True, env=env, capture_output=True)
    name = [f for f in os.listdir(out) if f.endswith(".tar.gz")][0]
    data = open(os.path.join(out, name), "rb").read()
    files["/ok/" + name] = data
    files["/bad/" + name] = bytes([data[0] ^ 1]) + data[1:]
    shutil.copy(os.path.join(out, name + ".manifest.json"), os.path.join(a.work, "pin.json"))
    info.update(name=name, pin=os.path.join(a.work, "pin.json"))
def add_tree(rev, root_dir):
    for root, _, fs in os.walk(root_dir):
        for f in fs:
            p = os.path.join(root, f)
            files["/%s/%s" % (rev, os.path.relpath(p, root_dir).replace(os.sep, "/"))] = open(p, "rb").read()


if a.model:
    add_tree(a.rev, a.model)
for spec in a.extra:
    rev, root_dir = spec.split("=", 1)
    add_tree(rev, root_dir)
with fakeserver.Server(files, cert, key) as srv:
    info["port"] = srv.port
    json.dump(info, open(a.info + ".tmp", "w"))
    os.replace(a.info + ".tmp", a.info)
    while True:
        time.sleep(3600)
