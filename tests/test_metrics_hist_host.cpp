// Host-only gate for the latency / length histograms behind /metrics (c590): the bucket layouts (sorted, vLLM's own `le`
// values all present), observe() at the edges (le is inclusive, past the last bound is +Inf, sum and count), merge, the
// stub engine's inter-token / per-request samples end to end through Engine::stats(), and the cost of observe() on the
// step thread (a micro-benchmark: it must stay a negligible part of a decode step). No GPU, no network.
// Copyright 2026 nxtlvltech. Added for an unofficial Qwen4-35B-A3B / Arc Pro B70 port of Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <mutex>
#include <random>
#include <thread>
#include <vector>

#include "xenithium/core/engine.hpp"
#include "xenithium/core/stub_engine.hpp"

using namespace xenithium::core;
static int fails = 0, checks = 0;
#define CHECK(c, name) do { ++checks; if (!(c)) { ++fails; std::printf("FAIL %s\n", name); } } while (0)

template <class H>
static bool sorted_bounds() {
  for (int i = 1; i < H::kBounds; ++i)
    if (!(H::bounds[i] > H::bounds[i - 1])) return false;
  return H::bounds[0] > 0;
}
template <class H>
static bool has_all(const std::vector<double>& ref) {
  for (double v : ref) {
    bool f = false;
    for (int i = 0; i < H::kBounds; ++i) f = f || std::fabs(H::bounds[i] - v) < 1e-12;
    if (!f) return false;
  }
  return true;
}
template <class H>
static uint64_t total(const H& h) {
  uint64_t t = 0;
  for (int i = 0; i <= H::kBounds; ++i) t += h.bucket[i];
  return t;
}

struct Sink : EventSink {
  std::mutex mu;
  int events = 0;
  void on_events(const Event* e, size_t n) override {
    std::lock_guard<std::mutex> lk(mu);
    for (size_t i = 0; i < n; ++i) events += e[i].n;
  }
};

int main() {
  // layouts: strictly increasing, vLLM's le values present (vLLM v1: TTFT, ITL, e2e / queue)
  CHECK(sorted_bounds<TtftHistogram>() && sorted_bounds<RequestHistogram>() && sorted_bounds<ItlHistogram>() &&
            sorted_bounds<TokensHistogram>() && sorted_bounds<Histogram>(),
        "layouts strictly increasing");
  CHECK(has_all<TtftHistogram>({0.001, 0.005, 0.01, 0.02, 0.04, 0.06, 0.08, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 7.5, 10, 20, 40, 80, 160, 640, 2560}),
        "TTFT layout has every vLLM le");
  CHECK(has_all<ItlHistogram>({0.01, 0.025, 0.05, 0.075, 0.1, 0.15, 0.2, 0.3, 0.4, 0.5, 0.75, 1, 2.5, 5, 7.5, 10, 20, 40, 80}),
        "ITL layout has every vLLM le");
  CHECK(has_all<RequestHistogram>({0.3, 0.5, 0.8, 1, 1.5, 2, 2.5, 5, 10, 15, 20, 30, 40, 50, 60, 120, 240, 480, 960, 1920, 7680}),
        "e2e / queue layout has every vLLM le");
  CHECK(has_all<Histogram>({0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 300}), "legacy layout unchanged");
  CHECK(Histogram::kBounds == 15, "legacy layout still 15 bounds");

  // c636: the ITL band that matters for the Metrics tab's percentiles (83 % of production samples land between 20 and
  // 35 ms): every 1 ms bound from 20 to 50 ms must exist, and inside that band no two consecutive bounds may be more
  // than 5 % apart, so interpolated p50 / p99 cannot drift by more than a few per cent. 0.021 / 0.020 is 1.05 exactly
  // in double, so "<= 1.05" needs no epsilon. The pair leaving the band (0.05 -> 0.075, ratio 1.5) is vLLM's own bound
  // and is kept by design, so it is printed as information and not checked.
  {
    std::vector<double> ms;
    for (int k = 20; k <= 50; ++k) ms.push_back(static_cast<double>(k) / 1000.0);
    CHECK(has_all<ItlHistogram>(ms), "ITL layout has every 1 ms bound from 20 to 50 ms");
    int lo = -1, hi = -1;
    for (int i = 0; i < ItlHistogram::kBounds; ++i) {
      if (std::fabs(ItlHistogram::bounds[i] - 0.020) < 1e-12) lo = i;
      if (std::fabs(ItlHistogram::bounds[i] - 0.050) < 1e-12) hi = i;
    }
    int pairs = 0, too_wide = 0;
    double worst = 0.0, worst_lo = 0.0, worst_hi = 0.0;
    if (lo >= 0 && hi > lo) {
      for (int i = lo + 1; i <= hi; ++i) {
        const double ratio = ItlHistogram::bounds[i] / ItlHistogram::bounds[i - 1];
        ++pairs;
        if (ratio > 1.05) ++too_wide;
        if (ratio > worst) {
          worst = ratio;
          worst_lo = ItlHistogram::bounds[i - 1];
          worst_hi = ItlHistogram::bounds[i];
        }
      }
    }
    std::printf("metrics-hist-host: ITL layout = %d bounds; %d consecutive pairs inside 20-50 ms, %d over 5 %%, worst ratio %.6f (%.3f -> %.3f s)\n",
                ItlHistogram::kBounds, pairs, too_wide, worst, worst_lo, worst_hi);
    if (lo >= 0 && hi >= 0 && hi + 1 < ItlHistogram::kBounds)
      std::printf("metrics-hist-host: band exit 0.05 -> %.3f s = %.4f x (vLLM bound, kept by design, not checked)\n",
                  ItlHistogram::bounds[hi + 1], ItlHistogram::bounds[hi + 1] / ItlHistogram::bounds[hi]);
    CHECK(too_wide == 0 && pairs == 30, "every consecutive pair inside 20-50 ms is within 5 % (30 pairs expected)");
  }

  // observe: le is inclusive, past the last bound = +Inf, per-bucket counts add up, sum / count
  {
    ItlHistogram h;
    h.observe(0.0);          // below the first bound
    h.observe(0.001);        // == first bound: in it
    h.observe(0.0010001);    // just past: the next bucket
    h.observe(0.008);        // an exact ms bound
    h.observe(80.0);         // == last bound
    h.observe(80.5);         // +Inf
    CHECK(h.bucket[0] == 2 && h.bucket[1] == 1 && h.bucket[ItlHistogram::kBounds - 1] == 1 && h.bucket[ItlHistogram::kBounds] == 1,
          "observe edges: le inclusive, +Inf");
    int i8 = 0;
    while (ItlHistogram::bounds[i8] != 0.008) ++i8;
    CHECK(h.bucket[i8] == 1, "observe: 8 ms lands in the le=0.008 bucket");
    CHECK(h.count == 6 && total(h) == 6 && std::fabs(h.sum - (0.001 + 0.0010001 + 0.008 + 80 + 80.5)) < 1e-9, "observe: count and sum");
    ItlHistogram g;
    g.observe(0.02);
    g.observe(0.5);
    merge_histogram(h, g);
    CHECK(h.count == 8 && total(h) == 8 && std::fabs(h.sum - (0.001 + 0.0010001 + 0.008 + 80 + 80.5 + 0.52)) < 1e-9, "merge adds buckets, sum, count");
  }
  // a random sample: every value in the bucket whose (previous bound, bound] contains it
  {
    std::mt19937_64 rng(583);
    std::lognormal_distribution<double> d(std::log(0.009), 0.7);
    ItlHistogram h;
    std::vector<double> v;
    for (int i = 0; i < 20000; ++i) {
      const double x = d(rng);
      v.push_back(x);
      h.observe(x);
    }
    uint64_t want[ItlHistogram::kBounds + 1] = {};
    for (double x : v) {
      int i = 0;
      while (i < ItlHistogram::kBounds && !(x <= ItlHistogram::bounds[i])) ++i;
      ++want[i];
    }
    bool same = true;
    for (int i = 0; i <= ItlHistogram::kBounds; ++i) same = same && want[i] == h.bucket[i];
    CHECK(same && h.count == 20000, "20000 random samples: buckets equal an independent count");
  }

  // the stub engine: a request's tokens come in steps; its inter-token gaps, prompt and generated lengths are observed
  {
    StubConfig sc;
    sc.model.name = "m";
    sc.model.max_model_len = 4096;
    sc.script = {1, 2, 3, 4, 5, 6, 7, 8};
    sc.step_ms = 3;
    sc.tokens_per_step = 3;
    sc.slots = 0;
    StubEngine eng(sc);
    Sink sink;
    eng.start(&sink);
    SamplingParams sp;
    sp.max_tokens = 20;
    for (uint64_t id = 1; id <= 3; ++id) eng.submit(id, std::vector<int32_t>(50 + 10 * id, 7), sp);
    for (int i = 0; i < 400 && eng.stats().requests_finished < 3; ++i) std::this_thread::sleep_for(std::chrono::milliseconds(10));
    eng.stop();
    const Stats st = eng.stats();
    CHECK(st.requests_finished == 3, "stub: 3 requests finished");
    CHECK(st.ttft.count == 3 && st.queue_time.count == 3 && st.e2e.count == 3, "stub: TTFT, queue, e2e: one sample per request");
    // 20 tokens: 1 at the prefill step, then 3 per step: 19 / 3 -> 7 more steps, so 7 gaps per request
    CHECK(st.itl.count == 21, "stub: 7 inter-token gaps per request (3 tokens a step), not one per token");
    CHECK(st.itl.count > 0 && st.itl.sum / static_cast<double>(st.itl.count) > 0.002 && st.itl.sum / static_cast<double>(st.itl.count) < 0.05,
          "stub: mean inter-token gap near the 3 ms step");
    CHECK(st.tpot.count == 3 && st.prompt_len.count == 3 && st.generation_len.count == 3, "stub: one per-request sample each");
    CHECK(std::fabs(st.prompt_len.sum - (60 + 70 + 80)) < 1e-9 && std::fabs(st.generation_len.sum - 60) < 1e-9, "stub: prompt 210, generated 60 tokens");
    CHECK(total(st.itl) == st.itl.count && total(st.ttft) == st.ttft.count, "stub: bucket totals equal counts");
  }

  // overhead of observe(): ITL = one call per running request per step. Median of 7 runs, ns per call, then the share of
  // a decode step (8 ms, B-Line's ~125 steps/s) for 64 requests, the engine's largest batch
  {
    std::mt19937_64 rng(1);
    std::lognormal_distribution<double> d(std::log(0.009), 0.8);
    std::vector<double> vals(1 << 16);
    for (auto& x : vals) x = d(rng);
    std::vector<double> runs;
    ItlHistogram h;
    for (int r = 0; r < 7; ++r) {
      const auto a = std::chrono::steady_clock::now();
      for (int k = 0; k < 40; ++k)
        for (double x : vals) {
          h.observe(x);
          asm volatile("" : : "r"(&h) : "memory");  // the compiler may not drop or batch the calls
        }
      const double ns = std::chrono::duration<double, std::nano>(std::chrono::steady_clock::now() - a).count() / (40.0 * vals.size());
      runs.push_back(ns);
    }
    std::sort(runs.begin(), runs.end());
    const double ns = runs[3];
    const double share = ns * 64.0 / 8e6 * 100.0;
    std::printf("metrics-hist-host: ITL observe() %.1f ns per call (median of 7); 64 requests per 8 ms step = %.4f %% of the step\n", ns, share);
    CHECK(h.count == 7ull * 40 * vals.size(), "the benchmark observed every value");
    CHECK(ns > 0.5 && ns < 250.0, "observe() between 0.5 and 250 ns");
    CHECK(share < 0.2, "observe() for 64 requests per step under 0.2 % of an 8 ms step");
    // the clock read per request per step (the other new cost)
    const auto a = std::chrono::steady_clock::now();
    volatile int64_t sink = 0;
    for (int i = 0; i < 2000000; ++i) sink = sink + std::chrono::steady_clock::now().time_since_epoch().count();
    const double cns = std::chrono::duration<double, std::nano>(std::chrono::steady_clock::now() - a).count() / 2e6;
    std::printf("metrics-hist-host: steady_clock::now() %.1f ns; 64 requests per step = %.4f %% of an 8 ms step\n", cns, cns * 64 / 8e6 * 100);
    CHECK(cns * 64.0 / 8e6 * 100.0 < 0.2, "the clock read per request per step under 0.2 % of an 8 ms step");
  }
  std::printf("metrics-hist-host: %d checks, %d failed\n", checks, fails);
  return fails ? 1 : 0;
}
