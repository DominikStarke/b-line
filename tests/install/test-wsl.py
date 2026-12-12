#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
# WSL2 mode and the 24 GB presets in the launch scripts (docs/wsl.md, docs/install.md "One 24 GB card"). Host only: no GPU,
# no network, no sudo; nothing outside WORKDIR is written. Every launch is a dry run (SERVE_DRY_RUN=1: the command is
# printed, nothing starts).
#   PYTHONDONTWRITEBYTECODE=1 python3 -I tests/install/test-wsl.py [WORKDIR]
# What it checks:
#   - scripts/start-server.sh over fake trees (BLINE_WSL_ROOT): WSL2 is detected (/dev/dxg + a Microsoft kernel, or /dev/dxg
#     with no xe driver), a preset's or the default's context and KV pool are capped at 131072 tokens, your own
#     XEN_CONTEXT / XEN_KV_POOL_TOKENS are kept, XEN_WSL_CONTEXT_CAP moves or turns off the cap, XEN_WSL=0 / 1 force the
#     mode, a bad value is refused; native Linux is untouched (no --wsl flag, the 1M preset context stays);
#   - scripts/b70/serve-1card.sh PRESET=qwen4-35b-a3b-24gb / -24gb-vision: the preset's slots, pool, context, reserve,
#     vision and hot ceiling reach the server's command line; your environment still wins; a bad PRESET is refused;
#   - the presets themselves: explicit-only, the numbers their headers cite, never picked automatically for the model;
#   - compose.wsl.yaml / scripts/docker.sh / docker/entrypoint.sh carry the WSL2 device, libraries and switch.
import os, shutil, subprocess, sys, tempfile

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
WORK = os.path.realpath(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="c580-wsl-"))
os.makedirs(WORK, exist_ok=True)
PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS  %s" % name)
    else:
        FAIL += 1
        print("FAIL  %s%s" % (name, ("\n      " + detail.strip().replace("\n", "\n      ")) if detail else ""))


def tree(name, version=None, dxg=False, xe=False):
    root = os.path.join(WORK, "roots", name)
    shutil.rmtree(root, ignore_errors=True)
    for d in ("proc", "dev", "sys/module"):
        os.makedirs(os.path.join(root, d))
    if version is not None:
        with open(os.path.join(root, "proc/version"), "w") as f:
            f.write(version)
    if dxg:
        open(os.path.join(root, "dev/dxg"), "w").close()
    if xe:
        os.makedirs(os.path.join(root, "sys/module/xe"))
    return root


WSL_KERNEL = "Linux version 6.6.87.2-microsoft-standard-WSL2 (root@x) (gcc 11.2.0) #1 SMP PREEMPT_DYNAMIC\n"
NATIVE = "Linux version 7.0.0-44-generic (buildd@lcy02) #44-Ubuntu SMP\n"
HOME = os.path.join(WORK, "home")
os.makedirs(HOME, exist_ok=True)


def base_env(**kw):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": HOME, "SERVE_DRY_RUN": "1", "XEN_TOPO_CHECK": "0", "LANG": "C"}
    env.update({k: v for k, v in kw.items() if v is not None})
    return env


def start_server(env, cwd=REPO):
    r = subprocess.run(["bash", os.path.join(cwd, "scripts", "start-server.sh")], cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout, r.stderr


def flag(cmdline, name):
    toks = cmdline.split()
    for i, t in enumerate(toks):
        if t == name and i + 1 < len(toks):
            return toks[i + 1]
    return None


# ---- start-server.sh: WSL2 mode ------------------------------------------------------------------------------------
wsl = tree("wsl", WSL_KERNEL, dxg=True)
noxe = tree("dxg-noxe", NATIVE, dxg=True)
native = tree("native", NATIVE, xe=True)

rc, out, err = start_server(base_env(BLINE_WSL_ROOT=wsl, XEN_MODEL_ENV="qwen4-35b-a3b"))
check("WSL2 tree: dry run exits 0", rc == 0, err)
check("WSL2 tree: --wsl on is passed to the server", flag(out, "--wsl") == "on", out)
check("WSL2 tree: the preset's 1M context is capped to 131072", flag(out, "--context") == "131072", out)
check("WSL2 tree: the preset's KV pool is capped to 131072", flag(out, "--kv-pool-tokens") == "131072", out)
check("WSL2 tree: the caps are said on stderr, with the shared-memory reason and docs/wsl.md",
      "context 1048576 -> 131072" in err and "shared memory" in err and "docs/wsl.md" in err and "WSL2 mode on" in err, err)

rc, out, err = start_server(base_env(BLINE_WSL_ROOT=noxe, XEN_MODEL_ENV="qwen4-35b-a3b"))
check("/dev/dxg with no xe driver (any kernel): WSL2 mode", rc == 0 and flag(out, "--wsl") == "on" and flag(out, "--context") == "131072", err)

rc, out, err = start_server(base_env(BLINE_WSL_ROOT=native, XEN_MODEL_ENV="qwen4-35b-a3b"))
check("native tree: no --wsl flag, the preset's 1M context and pool unchanged, nothing said about WSL2",
      rc == 0 and flag(out, "--wsl") is None and flag(out, "--context") == "1048576" and flag(out, "--kv-pool-tokens") == "1048576" and "WSL2" not in err, out + err)

rc, out, err = start_server(base_env(BLINE_WSL_ROOT=wsl))
check("WSL2 tree, no preset: the default context (262144) and the auto pool are capped to 131072",
      rc == 0 and flag(out, "--context") == "131072" and flag(out, "--kv-pool-tokens") == "131072", out + err)

rc, out, err = start_server(base_env(BLINE_WSL_ROOT=wsl, XEN_MODEL_ENV="qwen4-35b-a3b", XEN_CONTEXT="262144", XEN_KV_POOL_TOKENS="524288"))
check("WSL2 tree: your own XEN_CONTEXT / XEN_KV_POOL_TOKENS are kept (with a note)",
      rc == 0 and flag(out, "--context") == "262144" and flag(out, "--kv-pool-tokens") == "524288" and "is kept" in err, out + err)

rc, out, err = start_server(base_env(BLINE_WSL_ROOT=wsl, XEN_MODEL_ENV="qwen4-35b-a3b", XEN_KV_POOL_TOKENS="auto"))
check("WSL2 tree: XEN_KV_POOL_TOKENS=auto from the environment is no size choice: capped", rc == 0 and flag(out, "--kv-pool-tokens") == "131072", out + err)

settings = os.path.join(WORK, "server-wsl.env")
with open(settings, "w") as f:
    f.write("XEN_CONTEXT=200000\n")
rc, out, err = start_server(base_env(BLINE_WSL_ROOT=wsl, XEN_MODEL_ENV="qwen4-35b-a3b", SERVE_ENV=settings))
check("WSL2 tree: a context set in the settings file is yours: kept", rc == 0 and flag(out, "--context") == "200000" and flag(out, "--kv-pool-tokens") == "131072", out + err)

rc, out, err = start_server(base_env(BLINE_WSL_ROOT=wsl, XEN_MODEL_ENV="qwen4-35b-a3b", XEN_WSL_CONTEXT_CAP="262144"))
check("XEN_WSL_CONTEXT_CAP=262144 moves the cap", rc == 0 and flag(out, "--context") == "262144" and flag(out, "--kv-pool-tokens") == "262144", out + err)

rc, out, err = start_server(base_env(BLINE_WSL_ROOT=wsl, XEN_MODEL_ENV="qwen4-35b-a3b", XEN_WSL_CONTEXT_CAP="off"))
check("XEN_WSL_CONTEXT_CAP=off: no cap (the engine's other WSL2 parts stay on)",
      rc == 0 and flag(out, "--context") == "1048576" and flag(out, "--wsl") == "on", out + err)

rc, out, err = start_server(base_env(BLINE_WSL_ROOT=wsl, XEN_MODEL_ENV="qwen4-35b-a3b", XEN_WSL_CONTEXT_CAP="1000"))
check("XEN_WSL_CONTEXT_CAP=1000 (under 4096): refused, exit 1", rc == 1 and "XEN_WSL_CONTEXT_CAP" in err, err)

rc, out, err = start_server(base_env(BLINE_WSL_ROOT=wsl, XEN_MODEL_ENV="qwen4-35b-a3b", XEN_WSL="0"))
check("XEN_WSL=0 on a WSL2 tree: mode off (--wsl off, no caps)",
      rc == 0 and flag(out, "--wsl") == "off" and flag(out, "--context") == "1048576", out + err)

rc, out, err = start_server(base_env(BLINE_WSL_ROOT=native, XEN_MODEL_ENV="qwen4-35b-a3b", XEN_WSL="1"))
check("XEN_WSL=1 on a native tree: mode on (a test or a VM the probe misses)", rc == 0 and flag(out, "--wsl") == "on" and flag(out, "--context") == "131072", out + err)

rc, out, err = start_server(base_env(BLINE_WSL_ROOT=native, XEN_WSL="maybe"))
check("XEN_WSL=maybe: refused, exit 1", rc == 1 and "XEN_WSL=maybe" in err, err)

rc, out, err = start_server(base_env(BLINE_WSL_ROOT=wsl, XEN_MODEL_ENV="qwen4-35b-a3b", XEN_WSL_KEEPALIVE_S="0"))
check("XEN_WSL_KEEPALIVE_S=0: the start line says the keep-alive is off", rc == 0 and "idle keep-alive off" in err, err)

# ---- serve-1card.sh PRESET -------------------------------------------------------------------------------------------
# a mirror of the repo where the script may write models/<id>.env, with a stand-in server binary, model and drafter, and
# stand-ins for the oneAPI runtime and the NEO driver that env-neo.sh looks for (empty files: the dry run loads nothing)
mirror = os.path.join(WORK, "mirror")
shutil.rmtree(mirror, ignore_errors=True)
os.makedirs(os.path.join(mirror, "models"))
os.makedirs(os.path.join(mirror, "build"))
os.symlink(os.path.join(REPO, "scripts"), os.path.join(mirror, "scripts"))
os.symlink(os.path.join(REPO, "models", "presets"), os.path.join(mirror, "models", "presets"))
with open(os.path.join(mirror, "build", "xenithium-server"), "w") as f:
    f.write("#!/bin/sh\nexit 0\n")
os.chmod(os.path.join(mirror, "build", "xenithium-server"), 0o755)
model = os.path.join(WORK, "qwen4-w4")
drafter = os.path.join(WORK, "dflash2")
for d, cfg in ((model, '{"model_type": "qwen4_moe"}'), (drafter, '{"model_type": "dflash"}')):
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "config.json"), "w") as f:
        f.write(cfg)
onelib = os.path.join(WORK, "oneapi-lib")
os.makedirs(onelib, exist_ok=True)
open(os.path.join(onelib, "libsycl.so.8"), "w").close()
neo = os.path.join(WORK, "neo")
os.makedirs(os.path.join(neo, "root/usr/lib/x86_64-linux-gnu"), exist_ok=True)
open(os.path.join(neo, "root/usr/lib/x86_64-linux-gnu/libze_intel_gpu.so.1"), "w").close()


def serve_1card(**kw):
    env = base_env(MODEL=model, DRAFTER=drafter, ONEAPI_LIB=onelib, NEO_DIR=neo, BLINE_WSL_ROOT=native, XEN_ONEAPI=os.path.join(WORK, "no-oneapi"))
    env.update({k: v for k, v in kw.items() if v is not None})
    r = subprocess.run(["bash", "scripts/b70/serve-1card.sh"], cwd=mirror, env=env, capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout, r.stderr


rc, out, err = serve_1card()
check("serve-1card.sh without PRESET: dry run exits 0, the shipped 1-card defaults (16 slots, auto pool, vision on, reserve 1.6)",
      rc == 0 and flag(out, "--slots") == "16" and flag(out, "--kv-pool-tokens") == "auto" and flag(out, "--vision") == "1" and flag(out, "--reserve") == "1.6",
      out + err)
rc, out, err = serve_1card(PRESET="qwen4-35b-a3b-24gb")
check("PRESET=qwen4-35b-a3b-24gb: 4 slots, 131072 context and pool, vision off, reserve 1.6, --hot 9500",
      rc == 0 and flag(out, "--slots") == "4" and flag(out, "--context") == "131072" and flag(out, "--kv-pool-tokens") == "131072"
      and flag(out, "--vision") == "0" and flag(out, "--reserve") == "1.6" and flag(out, "--hot") == "9500" and flag(out, "--tp") == "1", out + err)
check("PRESET=qwen4-35b-a3b-24gb: the per-model file models/qwen4-35b-a3b-24gb.env is written with your MODEL",
      os.path.isfile(os.path.join(mirror, "models", "qwen4-35b-a3b-24gb.env"))
      and ("XEN_MODEL=" + model) in open(os.path.join(mirror, "models", "qwen4-35b-a3b-24gb.env")).read())
check("PRESET=qwen4-35b-a3b-24gb: the drafter and its feature tap are on (as every 1-card run)",
      flag(out, "--drafter-model") == drafter and flag(out, "--drafter-feat-tap") == "1", out)
rc, out, err = serve_1card(PRESET="qwen4-35b-a3b-24gb-vision")
check("PRESET=qwen4-35b-a3b-24gb-vision: vision on, --hot 8500, the same 128K pool",
      rc == 0 and flag(out, "--vision") == "1" and flag(out, "--hot") == "8500" and flag(out, "--kv-pool-tokens") == "131072", out + err)
rc, out, err = serve_1card(PRESET="qwen4-35b-a3b-24gb", XEN_SLOTS="2", XEN_HOT="9000")
check("PRESET + your XEN_SLOTS / XEN_HOT: yours win", rc == 0 and flag(out, "--slots") == "2" and flag(out, "--hot") == "9000", out + err)
rc, out, err = serve_1card(PRESET="../evil")
check("PRESET=../evil: refused (a name, not a path)", rc != 0 and "PRESET=../evil" in err, err)
rc, out, err = serve_1card(PRESET="no-such-preset")
check("PRESET=no-such-preset: refused, names the missing file", rc != 0 and "no models/presets/no-such-preset.env" in err, err)
rc, out, err = serve_1card(PRESET="qwen4-35b-a3b-24gb", BLINE_WSL_ROOT=wsl)
check("PRESET=qwen4-35b-a3b-24gb under WSL2: --wsl on, the preset's 131072 stays (no change needed)",
      rc == 0 and flag(out, "--wsl") == "on" and flag(out, "--context") == "131072" and flag(out, "--hot") == "9500", out + err)

# ---- the presets themselves ----------------------------------------------------------------------------------------------
def preset(name):
    vals = {}
    with open(os.path.join(REPO, "models", "presets", name + ".env")) as f:
        text = f.read()
    for line in text.splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            vals[k] = v
    return vals, text


p24, t24 = preset("qwen4-35b-a3b-24gb")
p24v, t24v = preset("qwen4-35b-a3b-24gb-vision")
check("24 GB presets are explicit-only (never picked for the model automatically)", p24.get("XEN_PRESET_EXPLICIT") == "1" and p24v.get("XEN_PRESET_EXPLICIT") == "1")
check("24 GB presets: one card, 128K context and pool, int8-v4 KV, reserve 1.6",
      all(p.get("XEN_Q38_TP") == "1" and p.get("XEN_CONTEXT") == "131072" and p.get("XEN_KV_POOL_TOKENS") == "131072" and p.get("XEN_KV") == "int8-v4"
          and p.get("XEN_RESERVE") == "1.6" for p in (p24, p24v)))
check("24 GB presets: vision off / on, hot ceiling 9500 / 8500", p24.get("XEN_VISION") == "0" and p24.get("XEN_HOT") == "9500" and p24v.get("XEN_VISION") == "1" and p24v.get("XEN_HOT") == "8500")
check("24 GB preset header cites the issue #6 counts (9,182 / 9,051-9,180) and the WSL2 report (9,500, DEVICE_LOST at 10,240)",
      "9,182" in t24 and "9,051" in t24 and "9,500" in t24 and "10,240" in t24 and "DEVICE_LOST" in t24 and "r/IntelArc" in t24)
check("24 GB vision preset cites the 8,500 vision-on report", "8,500" in t24v and "r/IntelArc" in t24v)
cookbook = open(os.path.join(REPO, "docs", "b70-cookbook.md")).read()
check("the cited issue #6 counts are in the cookbook (9182, 9051, 9060 / 9180, 9938)",
      "Hot experts 9182 of 10240" in cookbook and "9051 of 10240 on rc4" in cookbook and "9938 with the drafter off" in cookbook)
rc, out, err = start_server(base_env(BLINE_WSL_ROOT=native, XEN_MODEL=os.path.join(HOME, "models", "qwen4-35b-a3b-w4")))
check("auto lookup for the Qwen4 model folder picks qwen4-35b-a3b.env, never a 24 GB preset",
      rc == 0 and "presets/qwen4-35b-a3b.env" in err and "24gb" not in err, err)

# ---- Docker under WSL2 ------------------------------------------------------------------------------------------------
cw = open(os.path.join(REPO, "compose.wsl.yaml")).read()
check("compose.wsl.yaml: /dev/dxg replaces /dev/dri (!override), /usr/lib/wsl read-only, XEN_WSL=1, for server and tools",
      cw.count("devices: !override") == 2 and cw.count("- /dev/dxg:/dev/dxg") == 2 and cw.count("/usr/lib/wsl:/usr/lib/wsl:ro") == 2 and cw.count('XEN_WSL: "1"') == 2)
ds = open(os.path.join(REPO, "scripts", "docker.sh")).read()
check("scripts/docker.sh adds compose.wsl.yaml when /dev/dxg is there and /dev/dri is not (XEN_COMPOSE_WSL forces it)",
      "-f compose.wsl.yaml" in ds and "/dev/dxg" in ds and "XEN_COMPOSE_WSL" in ds)
ep = open(os.path.join(REPO, "docker", "entrypoint.sh")).read()
check("docker/entrypoint.sh adds /usr/lib/wsl/lib to the library path only when /dev/dxg is there", "/dev/dxg" in ep and "/usr/lib/wsl/lib" in ep)
for f in ("scripts/start-server.sh", "scripts/docker.sh", "docker/entrypoint.sh", "scripts/b70/serve-1card.sh"):
    r = subprocess.run(["bash", "-n", os.path.join(REPO, f)], capture_output=True, text=True)
    check("bash -n %s" % f, r.returncode == 0, r.stderr)

print("test-wsl: %d checks, %d failed" % (PASS + FAIL, FAIL))
sys.exit(1 if FAIL else 0)
