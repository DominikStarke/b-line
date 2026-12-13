#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#
# ITL histogram resolution test (c636), offline, stdlib-only (no numpy), fixed seed.
# 200,000 simulated inter-token gaps around 27 ms: 99 % lognormal (median 26.7 ms, sigma 0.12)
# plus 1 % uniform tail up to 45 ms. The gaps are bucketed twice - once with the OLD kBoundsItl
# layout (pre-c636, frozen in OLD_BOUNDS below) and once with the NEW layout parsed live from
# include/xenithium/core/engine.hpp - and p50 / p90 / p99 are read back with the exact function
# the Metrics tab uses, scripts/bline_ui_lib.py's hist_quantile. Each must land within 3 % of the
# exact sample quantile: the OLD coarse layout must FAIL that bar (that is the bug c636 fixes) and
# the NEW 1 ms layout (20-50 ms) must PASS. Both errors are printed.
# If engine.hpp still carries the old layout the NEW half cannot be proven and the run exits 2
# (BLOCKED-ON-SUB-2).
#   python3 -I tests/install/test-itl-resolution.py
# tests/install/test-ui.py imports this file and runs the same checks through its check().
import bisect
import importlib.util
import math
import os
import random
import re
import sys
import time

sys.dont_write_bytecode = True   # no tests/install/__pycache__ left in the tree

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.join(HERE, "..", "..")
ENGINE_HPP = os.path.join(REPO, "include", "xenithium", "core", "engine.hpp")

N_GAPS = 200000
SEED = 636001                     # fixed: the sample, the bucketing and the errors are reproducible
MEDIAN_S = 0.0267                 # lognormal median gap, 26.7 ms
SIGMA = 0.12                      # lognormal sigma in log space
TAIL_FRACTION = 0.01              # 1 % of gaps are a slow tail ...
TAIL_HI_S = 0.045                 # ... spread uniformly from 27 ms up to 45 ms
TAIL_LO_S = 0.027
TOL = 0.03                        # 3 % of the exact quantile

# The pre-c636 kBoundsItl (42 bounds, frozen here as the "old" side of the comparison; the C++
# layout this test replaces is read live from engine.hpp, never edited here).
OLD_BOUNDS = [0.001, 0.002, 0.003, 0.004, 0.005, 0.006, 0.007, 0.008, 0.009, 0.01,
              0.011, 0.012, 0.013, 0.014, 0.015, 0.016, 0.017, 0.018, 0.019, 0.02,
              0.022, 0.025, 0.03, 0.035, 0.04, 0.05, 0.075, 0.1, 0.15, 0.2, 0.3, 0.4,
              0.5, 0.75, 1, 2.5, 5, 7.5, 10, 20, 40, 80]

VLLM_ITL = [0.01, 0.025, 0.05, 0.075, 0.1, 0.15, 0.2, 0.3, 0.4, 0.5, 0.75, 1, 2.5, 5, 7.5, 10, 20, 40, 80]


def load_lib():
    """scripts/bline_ui_lib.py, exactly the way tests/install/test-ui.py loads it."""
    spec = importlib.util.spec_from_file_location("bline_ui_lib", os.path.join(REPO, "scripts", "bline_ui_lib.py"))
    lib = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lib)
    return lib


def cpp_bounds(name):
    """One layout's bounds from include/xenithium/core/engine.hpp (same parser as tests/install/test-ui.py)."""
    txt = open(ENGINE_HPP, encoding="utf-8").read()
    m = re.search(r"inline constexpr double %s\[\] = \{([^}]*)\};" % name, txt)
    return [float(x) for x in re.findall(r"[0-9.]+(?:e-?[0-9]+)?", re.sub(r"//[^\n]*", "", m.group(1)))] if m else []


def sample_gaps():
    """The 200,000 gaps, sorted: lognormal body + uniform slow tail, from the fixed seed."""
    rng = random.Random(SEED)
    xs = []
    for _ in range(N_GAPS):
        if rng.random() < TAIL_FRACTION:
            xs.append(rng.uniform(TAIL_LO_S, TAIL_HI_S))
        else:
            xs.append(rng.lognormvariate(math.log(MEDIAN_S), SIGMA))
    xs.sort()
    return xs


def exact_quantile(xs, q):
    """The exact sample quantile, same convention as tests/install/test-ui.py's sec_latency."""
    n = len(xs)
    return xs[min(n - 1, max(0, int(math.ceil(q * n)) - 1))]


def bucket_counts(xs, bounds):
    """Per-bucket counts of xs under bounds (one per bound plus +Inf), as the C++ server accumulates them."""
    cnt = [0] * (len(bounds) + 1)
    for x in xs:
        cnt[bisect.bisect_left(bounds, x)] += 1
    return cnt


def run(check, work=None):
    """The checks. check(section, name, cond, detail) is test-ui.py's; main() passes its own collector."""
    S = "itlres"
    lib = load_lib()
    new_b = cpp_bounds("kBoundsItl")
    xs = sample_gaps()
    old_cnt = bucket_counts(xs, OLD_BOUNDS)
    print("seed %d, %d gaps (99 %% lognormal median %.1f ms sigma %.2f + 1 %% uniform %.0f-%.0f ms)"
          % (SEED, N_GAPS, MEDIAN_S * 1000, SIGMA, TAIL_LO_S * 1000, TAIL_HI_S * 1000))
    print("OLD kBoundsItl: %d bounds (frozen pre-c636); engine.hpp kBoundsItl: %d bounds (live)"
          % (len(OLD_BOUNDS), len(new_b)))
    blocked = not new_b or not all(round(0.001 * k, 3) in new_b for k in range(20, 51))
    if not new_b or blocked:
        print("BLOCKED-ON-SUB-2: engine.hpp's kBoundsItl still lacks the 1 ms bounds 20-50 ms; "
              "the NEW-passes half cannot be proven until sub-2 lands. OLD errors below for reference.")
    print("%-6s %-12s %-12s %-10s %-12s %-10s" % ("q", "exact ms", "OLD ms", "OLD err", "NEW ms", "NEW err"))
    old_fail, new_ok, new_worse = 0, 0, 0
    for q in (0.5, 0.9, 0.99):
        e = exact_quantile(xs, q)
        g_old = lib.hist_quantile(q, OLD_BOUNDS, old_cnt)
        g_new = lib.hist_quantile(q, new_b, bucket_counts(xs, new_b)) if new_b else None
        err_old = 100.0 * (g_old - e) / e
        err_new = (100.0 * (g_new - e) / e) if (new_b and g_new is not None) else None
        print("%-6.2f %-12.4f %-12.4f %+8.3f%%  %-12s %-10s"
              % (q, e * 1000, g_old * 1000, err_old,
                 ("%.4f" % (g_new * 1000)) if g_new is not None else "n/a",
                 ("%+8.3f%%" % err_new) if err_new is not None else "n/a"))
        if abs(err_old) > 100.0 * TOL:
            old_fail += 1
        if g_new is not None and abs(err_new) <= 100.0 * TOL:
            new_ok += 1
        if err_new is not None and abs(err_new) >= abs(err_old):
            new_worse += 1
    check(S, "the new kBoundsItl in engine.hpp is strictly increasing, has no duplicates and keeps every vLLM le",
          new_b == sorted(set(new_b)) and set(VLLM_ITL) <= set(new_b), (len(new_b),))
    check(S, "the new kBoundsItl adds a 1 ms bound for every ms from 20 to 50 (sub-2's layout)",
          all(round(0.001 * k, 3) in new_b for k in range(20, 51)),
          [round(0.001 * k, 3) for k in range(20, 51) if round(0.001 * k, 3) not in new_b])
    check(S, "NEW bounds: p50 / p90 / p99 within 3 %% of the exact quantiles (%d/3)" % new_ok,
          new_ok == 3 and not blocked, (new_ok, "BLOCKED-ON-SUB-2" if blocked else ""))
    check(S, "OLD bounds: at least one percentile outside 3 %% (%d/3 outside: the coarse layout is the bug)" % old_fail,
          old_fail >= 1, old_fail)
    check(S, "NEW bounds beat OLD bounds on every percentile", new_worse == 0, new_worse)
    return blocked


def main():
    results = []

    def check(section, name, cond, detail=""):
        results.append((name, bool(cond)))
        print(("PASS  " if cond else "FAIL  ") + section + "  " + name + ((" -- " + str(detail)) if detail and not cond else ""))

    t0 = time.time()
    blocked = run(check)
    passed = sum(1 for _, ok in results if ok)
    failed = [n for n, ok in results if not ok]
    print("\n%d passed, %d failed in %.1fs%s" % (passed, len(failed), time.time() - t0,
                                                "  (BLOCKED-ON-SUB-2)" if blocked else ""))
    for n in failed:
        print("FAILED  " + n)
    if blocked:
        return 2
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())