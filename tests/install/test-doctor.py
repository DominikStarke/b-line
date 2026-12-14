#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
# Host tests for scripts/bline-doctor.py and `scripts/bline-ctl.sh doctor [--live|--json]`.
# Runs offline against fake sysfs/meminfo/procfs/dev-dri fixtures and ephemeral fake-backend.py on 127.0.0.1.
# Verifies JSON schema, every diagnostic check, exit codes, common fixes, and zero API key leakage.
#   PYTHONDONTWRITEBYTECODE=1 python3 -I tests/install/test-doctor.py [WORKDIR]
import atexit
import http.client
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
CTL = os.path.join(REPO, "scripts", "bline-ctl.sh")
DOCTOR = os.path.join(REPO, "scripts", "bline-doctor.py")
FAKE_BACKEND = os.path.join(HERE, "fake-backend.py")
KEY = "TESTKEY-DO-NOT-USE"

WORK = os.path.realpath(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="bline-doctor-"))
shutil.rmtree(WORK, ignore_errors=True)
os.makedirs(WORK, exist_ok=True)

PASS = FAIL = 0
PROCS = []


def cleanup():
    for p in PROCS:
        try:
            p.terminate()
        except OSError:
            pass
    for p in PROCS:
        try:
            p.wait(timeout=5)
        except Exception:
            pass


atexit.register(cleanup)


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS  %s" % name)
    else:
        FAIL += 1
        print("FAIL  %s%s" % (name, (" -- " + str(detail)[:400]) if detail else ""))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def wait_health(port, timeout=15, host="127.0.0.1"):
    end = time.time() + timeout
    while time.time() < end:
        try:
            c = http.client.HTTPConnection(host, port, timeout=2)
            c.request("GET", "/health")
            r = c.getresponse()
            r.read()
            c.close()
            if r.status == 200:
                return True
        except OSError:
            pass
        time.sleep(0.1)
    return False


def make_machine(tag, n, ram=256, extra_env=None):
    d = os.path.join(WORK, "m-" + tag)
    env = dict(os.environ, RENDER="1")
    if extra_env:
        env.update(extra_env)
    subprocess.run(["bash", os.path.join(HERE, "make-fake-machine.sh"), d, str(n), str(ram)],
                   check=True, env=env, stdout=subprocess.DEVNULL)
    # Create fake NEO + ZE loader + oneAPI 2026.2 + oneDNN so runtime check can be tested both ok and missing
    neo = os.path.join(d, "home", "neo-26.44.40734.8")
    os.makedirs(os.path.join(neo, "root", "usr", "lib", "x86_64-linux-gnu"), exist_ok=True)
    os.makedirs(os.path.join(neo, "root", "usr", "bin"), exist_ok=True)
    open(os.path.join(neo, "root", "usr", "lib", "x86_64-linux-gnu", "libze_intel_gpu.so.1"), "w").close()
    ocloc = os.path.join(neo, "root", "usr", "bin", "ocloc-26.44.1")
    open(ocloc, "w").write("#!/bin/sh\n")
    os.chmod(ocloc, 0o755)
    ze = os.path.join(d, "home", "ze-loader-1.34.0")
    os.makedirs(os.path.join(ze, "lib"), exist_ok=True)
    open(os.path.join(ze, "lib", "libze_loader.so.1"), "w").close()
    return d, neo, ze


def doc_env(d, neo, ze, home=None, extra=None):
    env = dict(os.environ)
    for k in ("BLINE_WSL_ROOT", "BLINE_LSPCI_FILE", "BLINE_NO_LSPCI", "BLINE_PROBE_CMD", "XEN_UNCOMPRESSED"):
        env.pop(k, None)
    env.update({
        "HOME": os.path.join(d, "home"),
        "BLINE_HOME": home or os.path.join(d, "home", ".bline"),
        "BLINE_SYSFS": os.path.join(d, "sys"),
        "BLINE_MEMINFO": os.path.join(d, "meminfo"),
        "BLINE_OS_RELEASE": os.path.join(d, "os-release"),
        "BLINE_DEV_DRI": os.path.join(d, "dev", "dri"),
        "BLINE_KERNEL": "7.3.8-070308-generic",
        "BLINE_FAKE_DISK_GB": "500",
        "BLINE_FAKE_MEMLOCK_KB": "unlimited",
        "BLINE_NO_LSPCI": "1",
        "NEO_DIR": neo,
        "ZE_LOADER_DIR": ze,
        "ONEAPI_ROOT": os.path.join(d, "oneapi"),
        "XEN_ONEAPI": os.path.join(d, "oneapi", "compiler", "2026.2.0"),
        "XEN_DNNL_ROOT": os.path.join(d, "oneapi", "dnnl", "2026.2.0"),
        "MODELS_DIR": os.path.join(d, "home", "models"),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    if extra:
        env.update(extra)
    return env


def run_ctl(args, env):
    return subprocess.run([CTL] + list(args), env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=30)


def by_id(doc):
    return {c["id"]: c for c in doc["checks"]}


print("== 1. bline-ctl.sh usage lists models and doctor; doctor works without layout")
d0, neo0, ze0 = make_machine("fresh", 2, 256, {"PCI_RCS": "00,00", "SHARED_SW": "1"})
env0 = doc_env(d0, neo0, ze0)
r_bad = run_ctl(["bad-subcmd"], env0)
check("bline-ctl.sh usage lists models, doctor, update, check-settings, reset-settings",
      r_bad.returncode == 2 and "models|" in r_bad.stderr and "doctor [--live|--json]" in r_bad.stderr
      and "update|check-settings|reset-settings" in r_bad.stderr, r_bad.stderr)

r_nolay = run_ctl(["doctor", "--json"], env0)
check("doctor --json without layout exits 0 (pre-install readiness check)", r_nolay.returncode == 0, r_nolay.stderr + r_nolay.stdout)
j0 = json.loads(r_nolay.stdout)
REQ_TOP = {"schema_version", "credit", "mode", "overall", "summary", "checks"}
REQ_CHK = {"id", "status", "summary", "details", "fix"}
check("JSON schema top-level and every check item matches contract",
      j0.get("schema_version") == 1 and j0.get("credit") == "B-Line, built on Niluthon's Xenithium"
      and REQ_TOP <= set(j0) and len(j0["checks"]) == 11
      and all(REQ_CHK <= set(c) and c["status"] in ("ok", "warn", "fail", "skip") for c in j0["checks"]),
      str(j0.get("summary")))
m0 = by_id(j0)
check("pre-install checks: os_kernel, cards (64 GB VRAM), render_nodes, pcie_topo, driver_runtime, memory_disk all ok",
      all(m0[k]["status"] == "ok" for k in ("os_kernel", "cards", "render_nodes", "pcie_topo", "driver_runtime", "memory_disk"))
      and m0["cards"]["details"]["total_vram_gib"] == 64,
      str({k: m0[k]["status"] for k in m0}))
check("pre-install skips layout_key, settings, server_health, probe_devices",
      all(m0[k]["status"] == "skip" for k in ("layout_key", "settings", "server_health", "probe_devices")),
      str({k: m0[k]["status"] for k in ("layout_key", "settings", "server_health", "probe_devices")}))

print("== 2. healthy live stack (bline-ctl.sh doctor + --live + --json + zero key leakage)")
home1 = os.path.join(d0, "home", ".bline-live")
os.makedirs(os.path.join(home1, "run"), exist_ok=True)
model_dir = os.path.join(d0, "home", "models", "qwen4-35b-a3b-w4")
os.makedirs(model_dir, exist_ok=True)
keyfile = os.path.join(home1, "api-key")
open(keyfile, "w").write(KEY + "\n")
os.chmod(keyfile, 0o600)
cport = free_port()
bproc = subprocess.Popen(
    [sys.executable, "-I", FAKE_BACKEND, "--port", str(cport), "--name", "doc1", "--key-file", keyfile],
    env=dict(os.environ, BLINE_TAG="%s:copy1" % home1),
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
PROCS.append(bproc)
sup = subprocess.Popen(
    ["/usr/bin/env", "BLINE_TAG=%s:supervisor" % home1, "sleep", "120"],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
PROCS.append(sup)
open(os.path.join(home1, "run", "copy1.pid"), "w").write("%d\n" % bproc.pid)
open(os.path.join(home1, "run", "supervisor.pid"), "w").write("%d\n" % sup.pid)
check("fake backend came up on port %d" % cport, wait_health(cport))

open(os.path.join(home1, "layout"), "w").write(
    "repo=%s\nscripts=%s\nmodel_kind=qwen4\nmodel=%s\nkeyfile=%s\n"
    "neo_dir=%s\nze_loader=%s\nxen_oneapi=%s\nxen_dnnl_root=%s\n"
    "host=127.0.0.1\ncopy_host=127.0.0.1\nport=%d\n"
    "copy copy1 0,1 %d -\n"
    % (REPO, os.path.join(REPO, "scripts"), model_dir, keyfile, neo0, ze0,
       os.path.join(d0, "oneapi", "compiler", "2026.2.0"),
       os.path.join(d0, "oneapi", "dnnl", "2026.2.0"), cport, cport)
)
subprocess.run([sys.executable, "-I", os.path.join(REPO, "scripts", "bline-update.py"),
                "init-meta", "--bline-home", home1, "--repo", REPO], check=True, stdout=subprocess.DEVNULL)

probe_script = (
    "echo 'Level Zero API 1.13, 2 device(s)'; "
    "printf '0    Intel(R) Graphics [0xe223]         0000:03:00.0      31.90   256       2800\\n'; "
    "printf '1    Intel(R) Graphics [0xe223]         0000:04:00.0      31.90   256       2800\\n'; "
    "echo 'peer 0 -> 1: yes (driver answer)'; echo 'peer 1 -> 0: yes (driver answer)'"
)
env1 = doc_env(d0, neo0, ze0, home=home1, extra={"BLINE_PROBE_CMD": probe_script})
r_std = run_ctl(["doctor"], env1)
check("healthy stack: standard human output exits 0, shows Summary and zero key leak",
      r_std.returncode == 0 and "Summary:" in r_std.stdout and "overall: ok" in r_std.stdout
      and KEY not in (r_std.stdout + r_std.stderr), r_std.stdout + r_std.stderr)

r_live = run_ctl(["doctor", "--live", "--json"], env1)
check("healthy stack: --live --json exits 0 with zero key leak",
      r_live.returncode == 0 and KEY not in (r_live.stdout + r_live.stderr), r_live.stdout + r_live.stderr)
jl = json.loads(r_live.stdout)
ml = by_id(jl)
check("--live: mode=live, overall=ok, all 11 checks ok, /v1/models 200 & keyless 401, probe sees 2 devices",
      jl["mode"] == "live" and jl["overall"] == "ok"
      and all(c["status"] == "ok" for c in jl["checks"])
      and ml["server_health"]["details"]["live_api"]["auth_models_status"] == 200
      and ml["server_health"]["details"]["live_api"]["unauth_models_status"] == 401
      and ml["probe_devices"]["details"]["device_count"] == 2,
      str({k: ml[k]["status"] for k in ml}))

print("== 2b. single-port /ui layout (ui_port == port on non-127.0.0.1 host, copy1 internal)")
home_sp = os.path.join(d0, "home", ".bline-singleport")
os.makedirs(os.path.join(home_sp, "run"), exist_ok=True)
k_sp = os.path.join(home_sp, "api-key")
open(k_sp, "w").write(KEY + "\n")
os.chmod(k_sp, 0o600)
sp_copy_port = free_port()
sp_ui_port = free_port()
sp_bproc = subprocess.Popen(
    [sys.executable, "-I", FAKE_BACKEND, "--port", str(sp_copy_port), "--name", "docsp", "--key-file", k_sp],
    env=dict(os.environ, BLINE_TAG="%s:copy1" % home_sp),
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
PROCS.append(sp_bproc)
sp_uiproc = subprocess.Popen(
    [sys.executable, "-I", os.path.join(REPO, "scripts", "bline-ui.py"),
     "--listen", "127.0.0.2:%d" % sp_ui_port,
     "--backend", "http://127.0.0.1:%d" % sp_copy_port,
     "--key-file", k_sp, "--bline-home", home_sp],
    env=dict(os.environ, BLINE_TAG="%s:ui" % home_sp),
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
PROCS.append(sp_uiproc)
sp_sup = subprocess.Popen(
    ["/usr/bin/env", "BLINE_TAG=%s:supervisor" % home_sp, "sleep", "120"],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
PROCS.append(sp_sup)
open(os.path.join(home_sp, "run", "copy1.pid"), "w").write("%d\n" % sp_bproc.pid)
open(os.path.join(home_sp, "run", "ui.pid"), "w").write("%d\n" % sp_uiproc.pid)
open(os.path.join(home_sp, "run", "supervisor.pid"), "w").write("%d\n" % sp_sup.pid)
check("single-port fake copy1 + bline-ui came up on 127.0.0.2:%d" % sp_ui_port,
      wait_health(sp_copy_port) and wait_health(sp_ui_port, host="127.0.0.2"))
open(os.path.join(home_sp, "layout"), "w").write(
    "repo=%s\nscripts=%s\nmodel_kind=qwen4\nmodel=%s\nkeyfile=%s\n"
    "neo_dir=%s\nze_loader=%s\nxen_oneapi=%s\nxen_dnnl_root=%s\n"
    "host=127.0.0.2\nport=%d\nui_port=%d\n"
    "copy copy1 0,1 %d -\n"
    % (REPO, os.path.join(REPO, "scripts"), model_dir, k_sp, neo0, ze0,
       os.path.join(d0, "oneapi", "compiler", "2026.2.0"),
       os.path.join(d0, "oneapi", "dnnl", "2026.2.0"), sp_ui_port, sp_ui_port, sp_copy_port)
)
subprocess.run([sys.executable, "-I", os.path.join(REPO, "scripts", "bline-update.py"),
                "init-meta", "--bline-home", home_sp, "--repo", REPO], check=True, stdout=subprocess.DEVNULL)
r_sp = run_ctl(["doctor", "--live", "--json"], doc_env(d0, neo0, ze0, home=home_sp, extra={"BLINE_PROBE_CMD": probe_script}))
j_sp = json.loads(r_sp.stdout)
m_sp = by_id(j_sp)
ui_port_rows = [r for r in m_sp["ports"]["details"].get("ports", []) if r.get("name") == "ui"]
check("single-port /ui on 127.0.0.2: doctor --live --json exits 0, probes ui on 127.0.0.2, /v1/models 200 & keyless 401, zero key leak",
      r_sp.returncode == 0 and j_sp["overall"] == "ok" and KEY not in (r_sp.stdout + r_sp.stderr)
      and ui_port_rows and ui_port_rows[0]["host"] == "127.0.0.2" and ui_port_rows[0]["listening"]
      and m_sp["server_health"]["status"] == "ok"
      and m_sp["server_health"]["details"]["live_api"]["auth_models_status"] == 200
      and m_sp["server_health"]["details"]["live_api"]["unauth_models_status"] == 401,
      str({k: m_sp[k]["status"] for k in m_sp}) + " | " + str(m_sp["ports"]) + " | " + str(m_sp["server_health"]))

print("== 3. failure and warning diagnostics + common fixes")
# 3a. Kernel 7.0 xe warning (troubleshooting.md:173)
r_k70 = run_ctl(["doctor", "--json"], doc_env(d0, neo0, ze0, home=home1, extra={"BLINE_KERNEL": "7.0.0-44-generic"}))
m_k70 = by_id(json.loads(r_k70.stdout))
check("kernel 7.0.0: warns UR_RESULT_ERROR_DEVICE_LOST / compute-runtime#948 with 7.3.8+ fix",
      r_k70.returncode == 0 and m_k70["os_kernel"]["status"] == "warn"
      and "DEVICE_LOST" in m_k70["os_kernel"]["summary"] and "7.3.8" in (m_k70["os_kernel"]["fix"] or ""),
      str(m_k70["os_kernel"]))

# 3b. Kernel 6.8 -> fail
r_k68 = run_ctl(["doctor", "--json"], doc_env(d0, neo0, ze0, home=home1, extra={"BLINE_KERNEL": "6.8.0-generic"}))
m_k68 = by_id(json.loads(r_k68.stdout))
check("kernel 6.8: fails (exit 1) with upgrade fix",
      r_k68.returncode == 1 and m_k68["os_kernel"]["status"] == "fail" and m_k68["os_kernel"]["fix"],
      str(m_k68["os_kernel"]))

# 3c. WSL2 -> fail
wsl = os.path.join(WORK, "wslroot")
os.makedirs(os.path.join(wsl, "dev"), exist_ok=True)
os.makedirs(os.path.join(wsl, "proc"), exist_ok=True)
open(os.path.join(wsl, "dev", "dxg"), "w").close()
open(os.path.join(wsl, "proc", "version"), "w").write("Linux version 6.6.87-microsoft-standard-WSL2\n")
r_wsl = run_ctl(["doctor", "--json"], doc_env(d0, neo0, ze0, home=home1, extra={"BLINE_WSL_ROOT": wsl}))
m_wsl = by_id(json.loads(r_wsl.stdout))
check("WSL2 (/dev/dxg): fails with docs/wsl.md fix",
      r_wsl.returncode == 1 and m_wsl["os_kernel"]["status"] == "fail" and "docs/wsl.md" in (m_wsl["os_kernel"]["fix"] or ""),
      str(m_wsl["os_kernel"]))

# 3d. Unreadable /dev/dri/renderD* -> fail with usermod fix
bad_dri = os.path.join(WORK, "bad-dri")
os.makedirs(bad_dri, exist_ok=True)
rn = os.path.join(bad_dri, "renderD128")
open(rn, "w").close()
os.chmod(rn, 0)
r_dri = run_ctl(["doctor", "--json"], doc_env(d0, neo0, ze0, home=home1, extra={"BLINE_DEV_DRI": bad_dri}))
os.chmod(rn, 0o600)
m_dri = by_id(json.loads(r_dri.stdout))
check("unreadable renderD*: fails with usermod -aG render,video fix",
      r_dri.returncode == 1 and m_dri["render_nodes"]["status"] == "fail"
      and "render,video" in (m_dri["render_nodes"]["fix"] or ""), str(m_dri["render_nodes"]))

# 3e. 1x B580 (12 GB) + low memlock + 32 GB RAM
d_s, neo_s, ze_s = make_machine("b580", 1, 31, {"CARD_DEV_ID": "0xe20b"})
r_s = run_ctl(["doctor", "--json"], doc_env(d_s, neo_s, ze_s, extra={"BLINE_FAKE_MEMLOCK_KB": "65536"}))
m_s = by_id(json.loads(r_s.stdout))
check("1x B580 (12 GB): detected with 12 GB VRAM and --small-cards warning",
      m_s["cards"]["status"] == "warn" and m_s["cards"]["details"]["total_vram_gib"] == 12
      and "--small-cards" in (m_s["cards"]["fix"] or ""), str(m_s["cards"]))
check("31 GiB RAM: memory_disk notes low-RAM mode",
      m_s["memory_disk"]["status"] == "warn" and "low-RAM" in m_s["memory_disk"]["summary"], str(m_s["memory_disk"]))

r_ml = run_ctl(["doctor", "--json"], doc_env(d0, neo0, ze0, extra={"BLINE_FAKE_MEMLOCK_KB": "65536"}))
m_ml = by_id(json.loads(r_ml.stdout))
check("low memlock (64 MiB) on 256 GiB host: warns with 99-bline-memlock.conf fix",
      m_ml["memory_disk"]["status"] == "warn" and "99-bline-memlock.conf" in (m_ml["memory_disk"]["fix"] or ""),
      str(m_ml["memory_disk"]))

# 3f. Cross-RC 4x B70 -> pcie_topo warn with --p2p host fix
d_x, neo_x, ze_x = make_machine("crossrc", 4, 256, {"PCI_RCS": "00,00,40,40"})
r_x = run_ctl(["doctor", "--json"], doc_env(d_x, neo_x, ze_x))
m_x = by_id(json.loads(r_x.stdout))
check("cross-RC 4x B70: pcie_topo warns and recommends --p2p host",
      m_x["pcie_topo"]["status"] == "warn" and "--p2p host" in (m_x["pcie_topo"]["fix"] or ""), str(m_x["pcie_topo"]))

# 3g. Key file mode 0644 -> warn chmod 600; missing key -> fail (zero key leak)
os.chmod(keyfile, 0o644)
r_km = run_ctl(["doctor", "--json"], env1)
os.chmod(keyfile, 0o600)
m_km = by_id(json.loads(r_km.stdout))
check("keyfile mode 0644: warns with chmod 600 fix and never leaks key",
      m_km["layout_key"]["status"] == "warn" and "chmod 600" in (m_km["layout_key"]["fix"] or "")
      and KEY not in r_km.stdout, str(m_km["layout_key"]))

# 3h. Port conflict (rogue listener on configured port while stack stopped)
home_conf = os.path.join(d0, "home", ".bline-conflict")
os.makedirs(os.path.join(home_conf, "run"), exist_ok=True)
k2 = os.path.join(home_conf, "api-key")
open(k2, "w").write(KEY + "\n")
os.chmod(k2, 0o600)
rogue = socket.socket()
rogue.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
rogue.bind(("127.0.0.1", 0))
rogue.listen(1)
rport = rogue.getsockname()[1]
open(os.path.join(home_conf, "layout"), "w").write(
    "repo=%s\nscripts=%s\nmodel_kind=qwen4\nmodel=%s\nkeyfile=%s\nneo_dir=%s\nze_loader=%s\n"
    "host=127.0.0.1\ncopy_host=127.0.0.1\nport=%d\ncopy copy1 0 %d -\n"
    % (REPO, os.path.join(REPO, "scripts"), model_dir, k2, neo0, ze0, rport, rport)
)
r_pc = run_ctl(["doctor", "--json"], doc_env(d0, neo0, ze0, home=home_conf))
rogue.close()
m_pc = by_id(json.loads(r_pc.stdout))
check("port conflict: ports check fails (exit 1) and names conflicting port",
      r_pc.returncode == 1 and m_pc["ports"]["status"] == "fail" and str(rport) in m_pc["ports"]["summary"],
      str(m_pc["ports"]))
check("stopped stack: standard mode warns server_health (not fail); --live fails server_health",
      m_pc["server_health"]["status"] == "warn"
      and by_id(json.loads(run_ctl(["doctor", "--live", "--json"], doc_env(d0, neo0, ze0, home=home_conf)).stdout))["server_health"]["status"] == "fail",
      str(m_pc["server_health"]))

# == 4. c643 F15: a runtime-only prebuilt host (libdnnl.so.3, no icpx, no unversioned libdnnl.so) is not a warning
print("== 4. c643 F15: runtime-only prebuilt host (libdnnl.so.3) reads ok, and the fix names the runtime package")
import importlib.util

_dspec = importlib.util.spec_from_file_location("bline_doctor", DOCTOR)
DOC = importlib.util.module_from_spec(_dspec)
_dspec.loader.exec_module(DOC)

rt = os.path.join(WORK, "runtime-only")
rt_repo = os.path.join(WORK, "prebuilt-repo")
os.makedirs(os.path.join(rt, "oneapi", "compiler", "2026.2", "lib"), exist_ok=True)
os.makedirs(os.path.join(rt, "oneapi", "dnnl", "2026.1", "lib"), exist_ok=True)
open(os.path.join(rt, "oneapi", "compiler", "2026.2", "lib", "libsycl.so.8"), "w").close()
dnnl3 = os.path.join(rt, "oneapi", "dnnl", "2026.1", "lib", "libdnnl.so.3")
open(dnnl3, "w").close()
os.makedirs(os.path.join(rt_repo, "build"), exist_ok=True)
open(os.path.join(rt_repo, "build", ".bline-prebuilt.json"), "w").write('{"schema": 1}\n')
empty_bin = os.path.join(WORK, "empty-bin")
os.makedirs(empty_bin, exist_ok=True)


def runtime_env(with_dnnl=True):
    """A host with NO icpx (empty PATH), no unversioned libdnnl.so and nothing in the system loader cache."""
    env = doc_env(d0, neo0, ze0, home=home1)
    env.update({
        "PATH": empty_bin,
        "BLINE_FAKE_LIBS": "",
        "ONEAPI_ROOT": os.path.join(rt, "oneapi"),
        "XEN_ONEAPI": os.path.join(rt, "oneapi", "compiler", "2026.2"),
        "XEN_DNNL_ROOT": os.path.join(rt, "oneapi", "dnnl", "2026.1"),
    })
    if not with_dnnl:
        if os.path.exists(dnnl3):
            os.remove(dnnl3)
    return env


def driver_check(env, repo):
    saved = dict(os.environ)
    try:
        os.environ.clear()
        os.environ.update(env)
        return DOC.check_driver_runtime({"neo_dir": neo0, "ze_loader": ze0}, False, repo)
    except TypeError as e:
        # the check does not take a repo yet: report it as a failed check, not a crashed suite
        return {"id": "driver_runtime", "status": "error", "summary": str(e), "details": {}, "fix": ""}
    finally:
        os.environ.clear()
        os.environ.update(saved)


rt_home = os.path.join(WORK, "bhome-rt")
os.makedirs(rt_home, exist_ok=True)
res = driver_check(runtime_env(True), rt_repo)
check("F15 runtime-only prebuilt host: driver_runtime is ok (no false oneDNN warning on libdnnl.so.3)",
      res["status"] == "ok" and res["details"].get("onednn_ok") is True
      and res["details"].get("oneapi_version") == "2026.2"
      and res["details"].get("prebuilt_runtime") is True, str(res))
rt_ver = getattr(DOC, "_oneapi_runtime_ver", None)
check("F15: the newest runtime release wins (compiler 2026.2, not oneDNN's 2026.1)",
      rt_ver is not None and rt_ver(os.path.join(rt, "oneapi")) == "2026.2",
      rt_ver(os.path.join(rt, "oneapi")) if rt_ver else "no _oneapi_runtime_ver()")
res_nopre = driver_check(runtime_env(True), os.path.join(WORK, "no-such-repo"))
check("F15: the same host WITHOUT the prebuilt marker still reads ok and is not called prebuilt",
      res_nopre["status"] == "ok" and res_nopre["details"].get("prebuilt_runtime") is False, str(res_nopre))

res_no = driver_check(runtime_env(False), rt_repo)
check("F15 prebuilt host with oneDNN genuinely missing: warns, and the fix names intel-oneapi-dnnl-2026.1 (no -devel)",
      res_no["status"] == "warn" and "intel-oneapi-dnnl-2026.1" in (res_no["fix"] or "")
      and "-devel" not in (res_no["fix"] or "") and res_no["details"].get("onednn_ok") is False, str(res_no))
res_old = driver_check(runtime_env(False), os.path.join(WORK, "no-such-repo"))
check("F15 a source host with oneDNN missing keeps the -devel advice (only the prebuilt host changes)",
      res_old["status"] == "warn" and "intel-oneapi-dnnl-devel-2026.1" in (res_old["fix"] or ""), str(res_old))
open(dnnl3, "w").close()

r_rt = subprocess.run([sys.executable, "-I", DOCTOR, "--bline-home", rt_home, "--repo", rt_repo, "--json"],
                      env=runtime_env(True), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
j_rt = json.loads(r_rt.stdout) if r_rt.stdout.strip() else {}
m_rt = by_id(j_rt).get("driver_runtime", {})
check("F15 end to end (bline-doctor.py --repo <prebuilt repo> --json): driver_runtime ok, zero key leak, exit 0",
      r_rt.returncode == 0 and m_rt.get("status") == "ok"
      and m_rt.get("details", {}).get("oneapi_version") == "2026.2"
      and m_rt.get("details", {}).get("onednn_ok") is True
      and KEY not in (r_rt.stdout + r_rt.stderr), (r_rt.returncode, str(m_rt)[:300]))

print("== 5. c649 N1/N8.3/N8.4: no-proxy + no-redirect _http_get, bracketed IPv6 host, broken-symlink libs")

TRAP = []


class TrapProxy(http.server.BaseHTTPRequestHandler):
    """A stand-in HTTP proxy: records every request line and Authorization header it is handed, then 502s."""

    def log_message(self, *_args):
        pass

    def _record(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        TRAP.append((self.command, self.path, self.headers.get("Authorization", "")))
        body = b'{"error":"trap proxy"}'
        self.send_response(502)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _record
    do_POST = _record
    do_CONNECT = _record


class RedirectServer(http.server.BaseHTTPRequestHandler):
    """/health 200, every other route 302 Found -> Location: the trap proxy's /steal."""
    location = ""

    def log_message(self, *_args):
        pass

    def do_GET(self):
        body = b""
        if self.path.split("?")[0] == "/health":
            body = b'{"status":"ok"}'
            self.send_response(200)
        else:
            self.send_response(302)
            self.send_header("Location", RedirectServer.location)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    do_POST = do_GET


trap_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TrapProxy)
threading.Thread(target=trap_srv.serve_forever, daemon=True).start()
trap_port = trap_srv.server_address[1]
redir_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectServer)
RedirectServer.location = "http://127.0.0.1:%d/steal" % trap_port
threading.Thread(target=redir_srv.serve_forever, daemon=True).start()
redir_port = redir_srv.server_address[1]

PROXY_VARS = ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
              "NO_PROXY", "no_proxy")
saved_proxy = {k: os.environ.get(k) for k in PROXY_VARS}
for k in PROXY_VARS:
    os.environ.pop(k, None)
os.environ["HTTP_PROXY"] = "http://127.0.0.1:%d" % trap_port
os.environ["http_proxy"] = "http://127.0.0.1:%d" % trap_port
try:
    TRAP.clear()
    got = DOC._http_get("http://127.0.0.1:1/v1/models", headers={"Authorization": "Bearer secret-probe"})
    check("N1: doctor._http_get on an unreachable port returns (0, b'') with HTTP_PROXY set and 0 trap hits",
          got == (0, b"") and not TRAP, (got, TRAP[:3]))
    TRAP.clear()
    got = DOC._http_get("http://127.0.0.1:%d/health" % redir_port,
                        headers={"Authorization": "Bearer secret-probe"})
    check("N1: doctor._http_get still reaches the real server (200) with HTTP_PROXY set; the trap saw nothing",
          got[0] == 200 and not TRAP, (got[0], TRAP[:3]))
    TRAP.clear()
    code, _body = DOC._http_get("http://127.0.0.1:%d/v1/models" % redir_port,
                                headers={"Authorization": "Bearer secret-probe"})
    check("N1: doctor._http_get reports the 302 instead of following it to the trap",
          code == 302 and not TRAP, (code, TRAP[:3]))
    check("N1: no Authorization header ever reached the trap proxy",
          not [h for _c, _p, h in TRAP], TRAP[:3])
finally:
    for k, val in saved_proxy.items():
        if val is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = val
trap_srv.shutdown()
trap_srv.server_close()
redir_srv.shutdown()
redir_srv.server_close()

url_host = getattr(DOC, "_url_host", None)
check("N8.3: doctor brackets an IPv6 host in a URL and leaves IPv4 and pre-bracketed hosts alone",
      url_host is not None and url_host("::1") == "[::1]" and url_host("2001:db8::1") == "[2001:db8::1]"
      and url_host("127.0.0.1") == "127.0.0.1" and url_host("[::1]") == "[::1]",
      [url_host(h) if url_host else None for h in ("::1", "2001:db8::1", "127.0.0.1", "[::1]")])
doc_src = open(DOCTOR, encoding="utf-8").read()
check("N8.3: both doctor URL builders (the /health probe and the --live base) bracket the host",
      '"http://%s:%d/health" % (_url_host(host), port)' in doc_src
      and 'base = "http://%s:%d" % (_url_host(main_host), main_port)' in doc_src,
      "source scan of scripts/bline-doctor.py")

sym_dir = os.path.join(WORK, "broken-symlink-oneapi")
os.makedirs(os.path.join(sym_dir, "lib"), exist_ok=True)
os.symlink("/nonexistent/libdnnl.so.3", os.path.join(sym_dir, "lib", "libdnnl.so.3"))
check("N8.4: a dangling libdnnl.so.3 symlink is not a oneDNN install (_has_dnnl is False)",
      DOC._has_dnnl(sym_dir) is False, DOC._has_dnnl(sym_dir))
dir_dir = os.path.join(WORK, "dir-named-like-a-lib")
os.makedirs(os.path.join(dir_dir, "lib", "libdnnl.so.3"), exist_ok=True)
check("N8.4: a DIRECTORY named libdnnl.so.3 is not a library (_has_dnnl is False)",
      DOC._has_dnnl(dir_dir) is False, DOC._has_dnnl(dir_dir))
real_dnnl = os.path.join(sym_dir, "lib", "libdnnl.so.3")
os.remove(real_dnnl)
open(real_dnnl, "w").close()
check("N8.4: the same path as a real file is a library again (_has_dnnl is True)",
      DOC._has_dnnl(sym_dir) is True, DOC._has_dnnl(sym_dir))
flat = os.path.join(WORK, "broken-flat-oneapi")
os.makedirs(flat, exist_ok=True)
os.symlink("/nonexistent/libsycl.so.8", os.path.join(flat, "libsycl.so.8"))
check("N8.4: a dangling libsycl.so.8 in the release root is not a SYCL runtime (_lib_matches is False)",
      DOC._lib_matches(flat, DOC.SYCL_PATS) is False, DOC._lib_matches(flat, DOC.SYCL_PATS))

print()
print("%d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
