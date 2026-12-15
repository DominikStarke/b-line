// Test-time MoE top-k override with per-token norm calibration (opt-in; XEN_MOE_TOPK / XEN_MOE_TOPK_NORM).
//
// A checkpoint trained with k_train routed experts per token can be run with another count r (fewer for less memory
// traffic, more for quality). Renormalising the picked weights to sum 1 then moves the norm the MoE block adds to the
// residual stream. Ebing and Glavas, "Watch Your Norms: On Test-Time Expert Reduction in Multilingual MoEs"
// (arXiv:2612.13386, EMNLP 2026), rescale the renormalised weights per token by their Eq. 4 (token_alpha):
//
//   alpha = sum_{i in top-r} p_i / sum_{j in top-k_train} p_j      p = softmax(router logits)
//   weight_i = (p_i / sum_{top-r} p) * alpha                       the shared expert is untouched
//
// The softmax denominator cancels in alpha, so the route needs only the exponentials of the picked logits relative to
// the largest one (the sums the route computes anyway), not the full softmax. For r == k_train alpha is exactly 1 and
// the setting is a no-op (the config sets norm_k = 0 then, so that path is the unmodified one).
//
// Pure C++ (no SYCL): the device routes (moe.cpp, moe_rows.cpp), the host reference (moe_route_ref) and the host gate
// share these functions, so the arithmetic is written once.
#pragma once
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace xenithium::kernels {

enum class MoeTopkNorm : int { none = 0, token_alpha = 1 };

// The route lists at most one pick per lane of its 16-lane sub-group, and the records hold kMoeMaxTopk (= 16) ids.
inline constexpr int kMoeTopkLanes = 16;

// -1 for a name that is not "none" or "token_alpha".
inline int moe_topk_norm_parse(std::string_view s) {
  if (s.empty() || s == "none") return static_cast<int>(MoeTopkNorm::none);
  if (s == "token_alpha") return static_cast<int>(MoeTopkNorm::token_alpha);
  return -1;
}
inline const char *moe_topk_norm_name(int n) { return n == static_cast<int>(MoeTopkNorm::token_alpha) ? "token_alpha" : "none"; }

// The effective settings of one run, from the checkpoint's k_train and the opt-in values (r == 0: unset).
struct MoeTopkPlan {
  int topk = 0;        // routed experts per token the engine runs (r; k_train when unset)
  int norm_k = 0;      // 0 = plain renormalisation (byte for byte the stock route); k_train = token_alpha active
  std::string error;   // non-empty = refused
};

// r: the override (0 = unset); norm: MoeTopkNorm; k_train: num_experts_per_tok of the checkpoint; experts: routed experts.
// Refuses r outside 1..min(16, experts) and token_alpha without an override or with k_train over 16 lanes.
inline MoeTopkPlan moe_topk_plan(int r, int norm, int k_train, int experts) {
  MoeTopkPlan p;
  p.topk = k_train;
  if (norm != static_cast<int>(MoeTopkNorm::none) && norm != static_cast<int>(MoeTopkNorm::token_alpha)) {
    p.error = "XEN_MOE_TOPK_NORM / --moe-topk-norm takes none or token_alpha";
    return p;
  }
  if (r < 0 || r > kMoeTopkLanes) {
    p.error = "--moe-topk / XEN_MOE_TOPK takes 1.." + std::to_string(kMoeTopkLanes) + " routed experts per token (0 = the checkpoint's " +
              std::to_string(k_train) + ")";
    return p;
  }
  if (r > experts) {
    p.error = "--moe-topk " + std::to_string(r) + " is more than the checkpoint's " + std::to_string(experts) + " routed experts";
    return p;
  }
  if (r == 0) {
    if (norm == static_cast<int>(MoeTopkNorm::token_alpha)) p.error = "XEN_MOE_TOPK_NORM=token_alpha needs --moe-topk / XEN_MOE_TOPK (it rescales a changed expert count)";
    return p;
  }
  if (norm == static_cast<int>(MoeTopkNorm::token_alpha) && (k_train < 1 || k_train > kMoeTopkLanes)) {
    p.error = "token_alpha: the checkpoint's k_train " + std::to_string(k_train) + " is outside 1.." + std::to_string(kMoeTopkLanes);
    return p;
  }
  p.topk = r;
  p.norm_k = (norm == static_cast<int>(MoeTopkNorm::token_alpha) && r != k_train) ? k_train : 0;
  return p;
}

// The picks the route has to make: r, or k_train when that is more (alpha's denominator sums the top-k_train).
inline constexpr int moe_topk_picks(int topk, int norm_k) { return norm_k > topk ? norm_k : topk; }

// Eq. 4 from the two sums of exp(logit - top logit): zr over the top-r picks, zk over the top-k_train picks.
inline constexpr float moe_token_alpha(float zr, float zk) { return zr / zk; }

// The weight of a pick whose exponential is ex: the renormalised weight, times alpha when norm_k > 0. With norm_k == 0
// this is `ex / zr`, the stock route's expression.
inline constexpr float moe_topk_weight(float ex, float zr, float zk, int norm_k) { return norm_k > 0 ? (ex / zr) * moe_token_alpha(zr, zk) : ex / zr; }

// The host reference of one row's route (what the device routes compute): logits = the row's E router logits already
// rounded to bf16. The top-r experts by value (ties: lower id; NaN last; -0 == +0), descending, ids[0..r) and the weights
// w[0..r): exp(logit - top) / sum over the r picks, times alpha when norm_k > 0 (picks beyond r, up to k_train, feed alpha only).
inline void moe_route_row_ref(const float *logits, int E, int r, int norm_k, int32_t *ids, float *w) {
  std::vector<std::pair<float, int>> v(static_cast<size_t>(E));
  for (int e = 0; e < E; ++e) v[static_cast<size_t>(e)] = {logits[e] == 0.f ? 0.f : logits[e], e};  // -0 == +0
  std::stable_sort(v.begin(), v.end(), [](const auto &a, const auto &b) {
    const bool an = std::isnan(a.first), bn = std::isnan(b.first);
    if (an != bn) return bn;  // NaN last
    return a.first > b.first;
  });
  float z = 0.f, zk = 0.f;
  std::vector<float> ex(static_cast<size_t>(r));
  for (int j = 0; j < r; ++j) {
    ex[static_cast<size_t>(j)] = std::exp(v[static_cast<size_t>(j)].first - v[0].first);
    z += ex[static_cast<size_t>(j)];
  }
  for (int j = 0; j < norm_k; ++j) zk += std::exp(v[static_cast<size_t>(j)].first - v[0].first);
  for (int j = 0; j < r; ++j) {
    ids[j] = v[static_cast<size_t>(j)].second;
    w[j] = moe_topk_weight(ex[static_cast<size_t>(j)], z, zk, norm_k);
  }
}

}  // namespace xenithium::kernels
