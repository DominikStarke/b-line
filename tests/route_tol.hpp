// The MoE route's selection rule on the host, and the tolerance for rows whose routing differs between two router
// GEMMs (moe_rows' prefill GEMM vs moe_decode's). Header only, no device code: tests/test_moe.cpp and
// tests/test_route_flip_host.cpp share it.
//
// Why a rule is needed: both paths rank the router's fp32 logits AFTER rounding each to bf16 (route key =
// ordered16(bf16 bits) << 16 | (0xffff - expert), in moe.cpp and moe_rows.cpp alike). The two GEMMs sum the 2048..2560
// products in different orders, so their fp32 logits differ by a few fp32 ulps; a logit within that distance of a
// bf16 rounding midpoint rounds to different bf16 values in the two paths. That moves the expert by one bf16 step
// (2^-6 for |logit| in [2, 4)): its top-k weight changes by about 1.6 % (past the 1e-5 bound), or it ties with, or
// passes, a neighbour (other order, or a different 8th expert).
#pragma once
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

namespace route_tol {

inline uint16_t bf16_bits_rne(float f) {  // round to nearest even, as the device's bf16(float)
  uint32_t u;
  std::memcpy(&u, &f, 4);
  if ((u & 0x7fffffffu) > 0x7f800000u) return 0x7fc0u;
  u += 0x7fffu + ((u >> 16) & 1u);
  return static_cast<uint16_t>(u >> 16);
}
inline float bf16_to_f(uint16_t b) {
  const uint32_t u = static_cast<uint32_t>(b) << 16;
  float f;
  std::memcpy(&f, &u, 4);
  return f;
}
inline uint32_t ordered16(uint32_t b) {
  if ((b & 0x7fffu) > 0x7f80u) return 0u;
  if (b == 0x8000u) b = 0u;
  return (b & 0x8000u) ? (~b & 0xffffu) : (b | 0x8000u);
}

// The route of one row of `E` logits: the K largest by (bf16 value, then lower id), descending; weights = softmax of
// the bf16 values (fp32 exp, relative to the largest), as topk_row / route_shape.
inline void host_route(const float *lg, int E, int K, int32_t *ids, float *w) {
  std::vector<uint32_t> key(static_cast<size_t>(E));
  for (int e = 0; e < E; ++e) key[static_cast<size_t>(e)] = (ordered16(bf16_bits_rne(lg[e])) << 16) | (0xffffu - static_cast<uint32_t>(e));
  std::vector<int> idx(static_cast<size_t>(E));
  for (int e = 0; e < E; ++e) idx[static_cast<size_t>(e)] = e;
  std::partial_sort(idx.begin(), idx.begin() + K, idx.end(), [&](int a, int b) { return key[static_cast<size_t>(a)] > key[static_cast<size_t>(b)]; });
  const float top = bf16_to_f(bf16_bits_rne(lg[idx[0]]));
  float z = 0.f, ex[64];
  for (int j = 0; j < K; ++j) {
    ids[j] = idx[static_cast<size_t>(j)];
    ex[j] = std::exp(bf16_to_f(bf16_bits_rne(lg[ids[j]])) - top);
    z += ex[j];
  }
  for (int j = 0; j < K; ++j) w[j] = ex[j] / z;
}

enum class Kind { exact, order, boundary, bad };  // bad: not explained by sub-tolerance logit noise
struct Verdict {
  Kind kind = Kind::exact;
  double max_gap = 0;   // largest |logit_a - logit_b| / max(1, |logit_b|) over the row's experts
  int worst_expert = -1;
  std::string why;
};

// Row r of path A (moe_rows) against path B (decode). a_* / b_*: that path's device ids, top-k weights and fp32 router
// logits (rows of the logit buffer: entries 0..E-1 the experts', entry E the shared gate's; the buffer's row stride is
// padded past E + 1 (test_moe: a multiple of 16), so the padding is never read as a logit). exact: same ids in order, weights within wtol. order: same
// set, other order, weights equal per id. boundary: they differ, but (1) every router logit of the row agrees to
// within `tol` (relative to max(1, |logit|)), and (2) each path's device ids / weights equal the host route of its own
// logits, i.e. the only difference between the paths is how a sub-tol logit difference rounded to bf16. Else bad.
inline Verdict judge(const int32_t *ai, const float *aw, const float *al, const int32_t *bi, const float *bw, const float *bl, int E, int K,
                     double tol = 1.0 / 4096, double wtol = 1e-5) {
  Verdict v;
  if (std::equal(ai, ai + K, bi)) {
    bool ok = true;
    for (int j = 0; j < K; ++j) ok &= std::fabs(aw[j] - bw[j]) <= wtol;
    if (ok) return v;
  } else {
    std::vector<int32_t> sa(ai, ai + K), sb(bi, bi + K);
    std::sort(sa.begin(), sa.end());
    std::sort(sb.begin(), sb.end());
    if (sa == sb) {
      bool ok = true;
      for (int j = 0; j < K; ++j)
        for (int i = 0; i < K; ++i)
          if (ai[j] == bi[i]) ok &= std::fabs(aw[j] - bw[i]) <= wtol;
      if (ok) {
        v.kind = Kind::order;
        return v;
      }
    }
  }
  v.kind = Kind::bad;
  for (int e = 0; e <= E; ++e) {
    const double g = std::fabs(static_cast<double>(al[e]) - bl[e]) / std::max(1.0, std::fabs(static_cast<double>(bl[e])));
    if (g > v.max_gap) v.max_gap = g, v.worst_expert = e;
  }
  if (v.max_gap > tol) {
    v.why = "router logits differ by more than the tolerance";
    return v;
  }
  auto own = [&](const int32_t *ids, const float *w, const float *lg) {
    std::vector<int32_t> hi(static_cast<size_t>(K));
    std::vector<float> hw(static_cast<size_t>(K));
    host_route(lg, E, K, hi.data(), hw.data());
    for (int j = 0; j < K; ++j)
      if (hi[static_cast<size_t>(j)] != ids[j] || std::fabs(hw[static_cast<size_t>(j)] - w[j]) > wtol) return false;
    return true;
  };
  if (!own(ai, aw, al)) {
    v.why = "path A's device route is not the bf16-key route of its own logits";
    return v;
  }
  if (!own(bi, bw, bl)) {
    v.why = "path B's device route is not the bf16-key route of its own logits";
    return v;
  }
  v.kind = Kind::boundary;
  return v;
}

// The shared gate a path stores: sigmoid(bf16(router logit E)) per row (moe.cpp route: rt->shared_gate[r]; moe_rows
// topk_row: sc.sg[r]); fp32, one per row, sigmoid already applied, not per token or per card.
inline bool gate_ok(float sg, const float *row_logits, int E, float tol = 1e-6f) {
  return std::fabs(sg - 1.f / (1.f + std::exp(-bf16_to_f(bf16_bits_rne(row_logits[E]))))) <= tol;
}

}  // namespace route_tol
