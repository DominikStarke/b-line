// c593: why moe_rows' routing differs from the decode path's on a few rows, and the tolerance that tells that apart from
// a real routing bug. Host only (no device): the router GEMM is run in two fp32 summation orders (sequential, as a
// scalar decode GEMM; 16-lane partial sums over k-blocks, as a dpas / XMX prefill GEMM), both rounded to bf16 for the
// route key. Checks: (1) the two orders agree to far less than a bf16 step on every logit, yet a few rows route
// differently (a logit near a bf16 rounding midpoint), (2) route_tol::judge accepts every such row as `boundary`,
// (3) judge rejects a real bug: a logit off by a bf16 step, an id list that is not the route of its logits.
#include <cstdio>
#include <cstdlib>
#include <random>
#include <vector>

#include "route_tol.hpp"

namespace {
int g_fail = 0;
void expect(bool ok, const std::string &what) {
  std::printf("[%s] %s\n", ok ? "PASS" : "FAIL", what.c_str());
  g_fail += !ok;
}
using route_tol::bf16_bits_rne;
using route_tol::bf16_to_f;
float rb(float f) { return bf16_to_f(bf16_bits_rne(f)); }

struct Dims {
  const char *name;
  int H, E, K, rows;
  uint32_t seed;
};

// logits [rows][E + 1] in two summation orders from the same bf16 x and bf16 router rows
void router(const Dims &d, std::vector<float> &seq, std::vector<float> &blk, std::vector<float> &xs_out) {
  std::mt19937 rng(d.seed);
  std::normal_distribution<float> nd(0.f, 1.f);
  const float ws = 0.7f / std::sqrt(static_cast<float>(d.H));  // top-k logits near 2, as the qwen4 case prints
  std::vector<float> w(static_cast<size_t>(d.E + 1) * d.H), x(static_cast<size_t>(d.rows) * d.H);
  for (auto &v : w) v = rb(nd(rng) * ws);
  for (auto &v : x) v = rb(nd(rng));
  const int n = d.E + 1;
  seq.assign(static_cast<size_t>(d.rows) * n, 0.f);
  blk.assign(seq.size(), 0.f);
  for (int r = 0; r < d.rows; ++r)
    for (int e = 0; e < n; ++e) {
      const float *a = &x[static_cast<size_t>(r) * d.H], *b = &w[static_cast<size_t>(e) * d.H];
      float s = 0.f;
      for (int k = 0; k < d.H; ++k) s += a[k] * b[k];  // bf16 x bf16 is exact in fp32
      float lane[16] = {}, t = 0.f;
      for (int k0 = 0; k0 < d.H; k0 += 128) {  // 128-k blocks, 16 lane partials each, then a tree
        float blkp[16] = {};
        for (int k = 0; k < 128; ++k) blkp[k % 16] += a[k0 + k] * b[k0 + k];
        for (int i = 0; i < 16; ++i) lane[i] += blkp[i];
      }
      for (int step = 8; step >= 1; step /= 2)
        for (int i = 0; i < step; ++i) lane[i] += lane[i + step];
      t = lane[0];
      seq[static_cast<size_t>(r) * n + e] = s;
      blk[static_cast<size_t>(r) * n + e] = t;
    }
  xs_out = std::move(x);
}
}  // namespace

int main() {
  const Dims cases[] = {{"qwen4 dims (h 2048, 256 experts, top-8)", 2048, 256, 8, 6000, 4242u + 300}, {"qwen3.8 dims (h 2560, 512 experts, top-10)", 2560, 512, 10, 3000, 77u}};
  size_t total_flip = 0;
  for (const Dims &d : cases) {
    std::vector<float> seq, blk, x;
    router(d, seq, blk, x);
    const int n = d.E + 1, K = d.K;
    size_t exact = 0, order = 0, boundary = 0, bad = 0, w_only = 0;
    double max_gap = 0;
    std::vector<int32_t> ai(K), bi(K);
    std::vector<float> aw(K), bw(K);
    for (int r = 0; r < d.rows; ++r) {
      const float *al = &blk[static_cast<size_t>(r) * n], *bl = &seq[static_cast<size_t>(r) * n];
      route_tol::host_route(al, d.E, K, ai.data(), aw.data());
      route_tol::host_route(bl, d.E, K, bi.data(), bw.data());
      const auto v = route_tol::judge(ai.data(), aw.data(), al, bi.data(), bw.data(), bl, d.E, K);
      max_gap = std::max(max_gap, v.max_gap);
      switch (v.kind) {
        case route_tol::Kind::exact: ++exact; break;
        case route_tol::Kind::order: ++order; break;
        case route_tol::Kind::boundary:
          ++boundary;
          w_only += std::equal(ai.begin(), ai.end(), bi.begin());
          break;
        case route_tol::Kind::bad: ++bad; std::printf("  bad row %d: %s (gap %.3g)\n", r, v.why.c_str(), v.max_gap); break;
      }
      if (v.kind == route_tol::Kind::boundary) {  // the swapped expert's logit sits next to a bf16 rounding midpoint
        double nearest = 1e9;
        for (int e = 0; e < n; ++e) {
          const float lo = rb(bl[e]);
          if (rb(al[e]) == lo) continue;
          const double mid = 0.5 * (static_cast<double>(lo) + rb(al[e]));
          nearest = std::min(nearest, std::fabs(bl[e] - mid) / std::max(1.0, std::fabs(static_cast<double>(bl[e]))));
        }
        expect(nearest <= v.max_gap * 2 + 1e-7, std::string(d.name) + " row " + std::to_string(r) + ": every flipped logit lies within the logit noise of a bf16 midpoint");
      }
    }
    char b[320];
    std::snprintf(b, sizeof b, "%s, %d rows: the two summation orders' routes: %zu identical, %zu order only, %zu boundary flips (%zu with the same ids, weights moved), %zu unexplained; largest logit gap %.2e (a bf16 step is 2^-8 = 3.9e-03 relative)", d.name, d.rows, exact, order, boundary, w_only, bad, max_gap);
    expect(bad == 0 && max_gap < 1.0 / 4096, b);
    total_flip += boundary;
  }
  std::printf("boundary flips seen over all rows: %zu\n", total_flip);
  expect(total_flip > 0, "the sample is large enough to show the effect (at least one boundary flip)");

  {  // judge refuses real differences
    const int E = 64, K = 4, n = E + 1;
    std::mt19937 rng(5);
    std::normal_distribution<float> nd(0.f, 1.f);
    std::vector<float> l(n), l2(n);
    for (auto &v : l) v = nd(rng);
    std::vector<int32_t> ai(K), bi(K);
    std::vector<float> aw(K), bw(K);
    route_tol::host_route(l.data(), E, K, ai.data(), aw.data());
    bi = ai, bw = aw;
    expect(route_tol::judge(ai.data(), aw.data(), l.data(), bi.data(), bw.data(), l.data(), E, K).kind == route_tol::Kind::exact, "judge: identical routes are exact");
    l2 = l;
    l2[static_cast<size_t>(ai[1])] += 0.0625f;  // a real difference: one logit moved four bf16 steps
    int32_t ci[8];
    float cw[8];
    route_tol::host_route(l2.data(), E, K, ci, cw);
    expect(route_tol::judge(ci, cw, l2.data(), bi.data(), bw.data(), l.data(), E, K).kind == route_tol::Kind::bad, "judge: a logit off by more than the tolerance is bad");
    auto ids_bad = ai;
    std::swap(ids_bad[0], ids_bad[K - 1]);
    auto w_bad = aw;
    std::swap(w_bad[0], w_bad[K - 1]);
    expect(route_tol::judge(ids_bad.data(), w_bad.data(), l.data(), bi.data(), bw.data(), l.data(), E, K).kind == route_tol::Kind::order ||
               route_tol::judge(ids_bad.data(), w_bad.data(), l.data(), bi.data(), bw.data(), l.data(), E, K).kind == route_tol::Kind::bad,
           "judge: a reordered list is order-only or bad, never a silent exact");
    auto ids_wrong = ai;
    ids_wrong[K - 1] = (ai[K - 1] + 1) % E;  // an id that is not the route of the logits, logits equal
    expect(route_tol::judge(ids_wrong.data(), aw.data(), l.data(), bi.data(), bw.data(), l.data(), E, K).kind == route_tol::Kind::bad, "judge: ids that are not the route of their own logits are bad even with equal logits");
  }
  {  // the device layout (c593 card run): the logit buffer's row stride is E + 1 padded to 16; the gate logit is entry E
    const int E = 256, K = 8, ld = (E + 1 + 15) / 16 * 16;  // 272: entries E + 1 .. 271 are padding (zero weights: logit 0)
    std::mt19937 rng(9);
    std::normal_distribution<float> nd(0.f, 1.f);
    std::vector<float> row(ld, 0.f);
    for (int e = 0; e <= E; ++e) row[static_cast<size_t>(e)] = nd(rng) * 0.7f;
    row[E] = 1.3f;  // the gate logit
    std::vector<int32_t> ids(K);
    std::vector<float> w(K);
    route_tol::host_route(row.data(), E, K, ids.data(), w.data());
    const float sg = 1.f / (1.f + std::exp(-rb(row[E])));  // what both paths store: sigmoid(bf16(logit E))
    expect(route_tol::gate_ok(sg, row.data(), E), "gate check: sigmoid(bf16(logit E)) of the padded row matches");
    const float old_sg_ref = 1.f / (1.f + std::exp(-rb(row[ld - 1])));  // the c593 first version read the last padded entry (logit 0 -> 0.5)
    expect(std::fabs(sg - old_sg_ref) > 1e-3f, "the padded last entry is not the gate (reading it, as the first c593 version did, reports a false mismatch on every row)");
    expect(route_tol::judge(ids.data(), w.data(), row.data(), ids.data(), w.data(), row.data(), E, K).kind == route_tol::Kind::exact, "judge on a padded row: identical routes are exact");
  }
  std::printf(g_fail ? "FAILED: %d failure(s)\n" : "all passed\n", g_fail);
  return g_fail ? 1 : 0;
}
