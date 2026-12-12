// Host gate for the opt-in test-time MoE top-k override with per-token norm calibration (XEN_MOE_TOPK, XEN_MOE_TOPK_NORM; Ebing and
// Glavas, arXiv 2612.13386, Eq. 4 token_alpha). No GPU.
//  - the routing math (moe_route_row_ref, which is also the engine's host reference moe_route_ref) against an independent double
//    precision reference of Eq. 4 on the FULL softmax, random logits, r = 1..16, k_train 8, 256 experts: ids, weights, their sum (= alpha)
//  - the device route's lane algorithm (picks = max(r, k_train), sums over the lanes < r and < k_train, alpha = z / zk) replayed
//    lane by lane on the same logits against the reference
//  - default path identity: norm_k 0 gives exactly the stock weights (ex / z, bit for bit) for every r; r == k_train with token_alpha
//    is planned as norm_k 0, and a forced norm_k = k_train gives alpha == 1 exactly
//  - bounds and refusals (plan, names, Config::apply_moe_topk), idempotence, k_train kept
//  - the lane limit the kernels rely on (kMoeMaxTopk in moe.hpp is the 16 lanes of a route's sub-group)
// Copyright 2026 nxtlvltech. Added for an unofficial Qwen4-35B-A3B / Arc Pro B70 port of Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <random>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

#include "xenithium/arch/qwen38/arch.hpp"
#include "xenithium/kernels/moe/moe_topk_norm.hpp"

namespace {
namespace k = xenithium::kernels;
namespace q38 = xenithium::arch::qwen38;

int g_checks = 0, g_failures = 0;
#define CHECK(cond, ...)                                \
  do {                                                  \
    ++g_checks;                                         \
    if (!(cond)) {                                      \
      ++g_failures;                                     \
      std::printf("[FAIL] %s:%d ", __FILE__, __LINE__); \
      std::printf(__VA_ARGS__);                         \
      std::printf("\n");                                \
    }                                                   \
  } while (0)

float bf16_round(float f) {  // round to nearest even to bf16 and back
  uint32_t u;
  std::memcpy(&u, &f, 4);
  u += 0x7fffu + ((u >> 16) & 1u);
  u &= 0xffff0000u;
  std::memcpy(&f, &u, 4);
  return f;
}
uint32_t bf16_bits(float f) {
  uint32_t u;
  std::memcpy(&u, &f, 4);
  return u >> 16;
}

std::vector<float> random_logits(std::mt19937 &g, int E, float scale) {
  std::normal_distribution<float> n(0.f, scale);
  std::vector<float> l(static_cast<size_t>(E));
  for (auto &x : l) x = bf16_round(n(g));
  return l;
}

// Independent reference: the full softmax in double, Eq. 4 as written in the paper.
struct Eq4 {
  std::vector<int> ids;
  std::vector<double> w;  // renormalised top-r weights times alpha
  double alpha = 1;
};
Eq4 eq4(const std::vector<float> &l, int r, int k_train, bool norm) {
  const int E = static_cast<int>(l.size());
  std::vector<int> ord(static_cast<size_t>(E));
  for (int i = 0; i < E; ++i) ord[static_cast<size_t>(i)] = i;
  std::stable_sort(ord.begin(), ord.end(), [&](int a, int b) { return l[static_cast<size_t>(a)] > l[static_cast<size_t>(b)]; });
  double mx = l[static_cast<size_t>(ord[0])], den = 0;
  for (int i = 0; i < E; ++i) den += std::exp(static_cast<double>(l[static_cast<size_t>(i)]) - mx);
  std::vector<double> p(static_cast<size_t>(E));
  for (int i = 0; i < E; ++i) p[static_cast<size_t>(i)] = std::exp(static_cast<double>(l[static_cast<size_t>(i)]) - mx) / den;
  double pr = 0, pk = 0;
  for (int j = 0; j < r; ++j) pr += p[static_cast<size_t>(ord[static_cast<size_t>(j)])];
  for (int j = 0; j < k_train; ++j) pk += p[static_cast<size_t>(ord[static_cast<size_t>(j)])];
  Eq4 o;
  o.alpha = norm ? pr / pk : 1.0;
  for (int j = 0; j < r; ++j) {
    o.ids.push_back(ord[static_cast<size_t>(j)]);
    o.w.push_back(p[static_cast<size_t>(ord[static_cast<size_t>(j)])] / pr * o.alpha);
  }
  return o;
}

// The device route's lane algorithm replayed (moe.cpp route / moe_rows.cpp topk_row): 16 lanes; pick j goes to lane j for j < picks;
// ex on lanes < r, exn on lanes < norm_k; the sums are sub-group reductions (here a pairwise tree, a different order than the
// reference's sequential sum, as on the device).
float tree_sum16(const float (&v)[16]) {
  float t[16];
  for (int i = 0; i < 16; ++i) t[i] = v[i];
  for (int w = 8; w >= 1; w /= 2)
    for (int i = 0; i < w; ++i) t[i] += t[i + w];
  return t[0];
}
void lane_route(const std::vector<float> &l, int r, int norm_k, int32_t *ids, float *w) {
  const int E = static_cast<int>(l.size());
  std::vector<uint32_t> key(static_cast<size_t>(E));
  for (int e = 0; e < E; ++e) {  // ordered16(bf16 bits) << 16 | (0xffff - e): the larger value, then the lower id
    uint32_t b = bf16_bits(l[static_cast<size_t>(e)]);
    b = b == 0x8000u ? 0u : b;
    const uint32_t o = (b & 0x8000u) ? (~b & 0xffffu) : (b | 0x8000u);
    key[static_cast<size_t>(e)] = (o << 16) | (0xffffu - static_cast<uint32_t>(e));
  }
  const int picks = k::moe_topk_picks(r, norm_k);
  uint32_t mine[16] = {};
  uint32_t top = 0;
  for (int j = 0; j < picks; ++j) {
    const uint32_t m = *std::max_element(key.begin(), key.end());
    for (auto &x : key) x = x == m ? 0u : x;
    if (j == 0) top = m;
    mine[j] = m;
  }
  auto value = [](uint32_t kk) {
    const uint32_t o = kk >> 16;
    const uint32_t vb = (o & 0x8000u) ? (o ^ 0x8000u) : (~o & 0xffffu);
    const uint32_t u = vb << 16;
    float f;
    std::memcpy(&f, &u, 4);
    return f;
  };
  float ex[16] = {}, exn[16] = {};
  for (int lane = 0; lane < 16; ++lane) {
    ex[lane] = lane < r ? std::exp(value(mine[lane]) - value(top)) : 0.f;
    exn[lane] = lane < norm_k ? std::exp(value(mine[lane]) - value(top)) : 0.f;
  }
  const float z = tree_sum16(ex);
  float zk = 0.f;
  if (norm_k > 0) zk = tree_sum16(exn);
  for (int lane = 0; lane < r; ++lane) {
    ids[lane] = static_cast<int32_t>(0xffffu - (mine[lane] & 0xffffu));
    w[lane] = k::moe_topk_weight(ex[lane], z, zk, norm_k);
  }
}

std::string read_file(const std::string &p) {
  std::ifstream f(p);
  std::stringstream ss;
  ss << f.rdbuf();
  return ss.str();
}
}  // namespace

int main() {
  std::mt19937 g(587);
  const int E = 256, KT = 8;
  const int rs[] = {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 14, 15, 16};

  // 1 + 2: Eq. 4 against the full-softmax reference, and the lane replay against the host reference
  double worst_ref = 0, worst_lane = 0;
  int rows = 0;
  for (int t = 0; t < 400; ++t) {
    const float scale = (t % 4 == 0) ? 0.5f : (t % 4 == 1) ? 1.5f : (t % 4 == 2) ? 3.f : 6.f;  // flat to peaked routers
    const auto l = random_logits(g, E, scale);
    for (int r : rs) {
      for (int norm = 0; norm < 2; ++norm) {
        const int nk = norm && r != KT ? KT : 0;
        std::vector<int32_t> ids(16);
        std::vector<float> w(16);
        k::moe_route_row_ref(l.data(), E, r, nk, ids.data(), w.data());
        const Eq4 e = eq4(l, r, KT, nk != 0);
        bool same = true;
        double sum = 0;
        for (int j = 0; j < r; ++j) {
          same = same && ids[static_cast<size_t>(j)] == e.ids[static_cast<size_t>(j)];
          const double rel = std::fabs(w[static_cast<size_t>(j)] - e.w[static_cast<size_t>(j)]) / e.w[static_cast<size_t>(j)];
          worst_ref = std::max(worst_ref, rel);
          sum += w[static_cast<size_t>(j)];
        }
        CHECK(same, "r=%d norm=%d trial %d: ids differ from the full-softmax top-r", r, nk, t);
        CHECK(std::fabs(sum - e.alpha) < 2e-5, "r=%d norm=%d trial %d: weights sum %.7f, alpha %.7f", r, nk, t, sum, e.alpha);
        if (nk == 0) CHECK(std::fabs(sum - 1.0) < 2e-5, "r=%d trial %d: stock weights sum %.7f", r, t, sum);
        // the lane replay
        std::vector<int32_t> li(16);
        std::vector<float> lw(16);
        lane_route(l, r, nk, li.data(), lw.data());
        for (int j = 0; j < r; ++j) {
          CHECK(li[static_cast<size_t>(j)] == ids[static_cast<size_t>(j)], "r=%d norm=%d trial %d lane %d: id %d vs %d", r, nk, t, j, li[static_cast<size_t>(j)], ids[static_cast<size_t>(j)]);
          worst_lane = std::max(worst_lane, static_cast<double>(std::fabs(lw[static_cast<size_t>(j)] - w[static_cast<size_t>(j)]) / w[static_cast<size_t>(j)]));
        }
        ++rows;
      }
    }
  }
  CHECK(worst_ref < 5e-6, "engine route vs Eq. 4 (double, full softmax): worst relative error %.3g", worst_ref);
  CHECK(worst_lane < 5e-6, "lane replay vs host reference: worst relative error %.3g", worst_lane);
  std::printf("[info] %d routes, worst rel error vs Eq. 4 %.3g, lane replay %.3g\n", rows, worst_ref, worst_lane);

  // 3: default-path identity. The stock expression is ex / z over the top-r in a sequential sum (the pre-existing reference).
  for (int t = 0; t < 200; ++t) {
    const auto l = random_logits(g, E, 2.f);
    for (int r : rs) {
      std::vector<int32_t> ids(16);
      std::vector<float> w(16);
      k::moe_route_row_ref(l.data(), E, r, 0, ids.data(), w.data());
      std::vector<int> ord(static_cast<size_t>(E));
      for (int i = 0; i < E; ++i) ord[static_cast<size_t>(i)] = i;
      std::stable_sort(ord.begin(), ord.end(), [&](int a, int b) { return l[static_cast<size_t>(a)] > l[static_cast<size_t>(b)]; });
      float z = 0.f;
      std::vector<float> ex(static_cast<size_t>(r));
      for (int j = 0; j < r; ++j) {
        ex[static_cast<size_t>(j)] = std::exp(l[static_cast<size_t>(ord[static_cast<size_t>(j)])] - l[static_cast<size_t>(ord[0])]);
        z += ex[static_cast<size_t>(j)];
      }
      bool bits = true;
      for (int j = 0; j < r; ++j) {
        const float stock = ex[static_cast<size_t>(j)] / z;
        bits = bits && std::memcmp(&stock, &w[static_cast<size_t>(j)], 4) == 0 && ids[static_cast<size_t>(j)] == ord[static_cast<size_t>(j)];
      }
      CHECK(bits, "norm_k 0, r=%d trial %d: not bit-identical to the stock route", r, t);
      // forcing norm_k = r (r == k_train): alpha is z / z == 1 exactly, the weights do not move
      std::vector<float> w2(16);
      std::vector<int32_t> i2(16);
      k::moe_route_row_ref(l.data(), E, r, r, i2.data(), w2.data());
      CHECK(std::memcmp(w.data(), w2.data(), static_cast<size_t>(r) * 4) == 0, "norm_k == r, r=%d trial %d: alpha is not exactly 1", r, t);
    }
  }
  CHECK(k::moe_token_alpha(0.75f, 0.75f) == 1.0f, "alpha of equal sums is exactly 1");
  CHECK(k::moe_topk_weight(0.3f, 1.7f, 9.9f, 0) == 0.3f / 1.7f, "moe_topk_weight with norm_k 0 is ex / z");

  // 4: bounds and refusals
  {
    const auto p = k::moe_topk_plan(0, 0, 8, 256);
    CHECK(p.error.empty() && p.topk == 8 && p.norm_k == 0, "unset: the checkpoint's 8, no calibration");
  }
  {
    const auto p = k::moe_topk_plan(0, 1, 8, 256);
    CHECK(!p.error.empty() && p.error.find("needs --moe-topk") != std::string::npos, "token_alpha without an override is refused: %s", p.error.c_str());
  }
  for (int r = 1; r <= 16; ++r) {
    const auto p = k::moe_topk_plan(r, 0, 8, 256);
    CHECK(p.error.empty() && p.topk == r && p.norm_k == 0, "r=%d none", r);
    const auto q = k::moe_topk_plan(r, 1, 8, 256);
    CHECK(q.error.empty() && q.topk == r && q.norm_k == (r == 8 ? 0 : 8), "r=%d token_alpha: norm_k %d", r, q.norm_k);
  }
  CHECK(!k::moe_topk_plan(17, 0, 8, 256).error.empty(), "17 is refused (16 lanes)");
  CHECK(!k::moe_topk_plan(-1, 0, 8, 256).error.empty(), "-1 is refused");
  CHECK(!k::moe_topk_plan(64, 1, 8, 256).error.empty(), "64 is refused");
  CHECK(!k::moe_topk_plan(12, 0, 8, 8).error.empty(), "more than the routed experts is refused");
  CHECK(!k::moe_topk_plan(4, 2, 8, 256).error.empty(), "an unknown norm value is refused");
  CHECK(!k::moe_topk_plan(4, 1, 20, 256).error.empty(), "token_alpha with a k_train past the 16 lanes is refused");
  CHECK(k::moe_topk_plan(4, 0, 20, 256).error.empty(), "plain override with a k_train past 16 is fine");
  CHECK(k::moe_topk_norm_parse("") == 0 && k::moe_topk_norm_parse("none") == 0 && k::moe_topk_norm_parse("token_alpha") == 1, "names");
  CHECK(k::moe_topk_norm_parse("global_alpha") == -1 && k::moe_topk_norm_parse("Token_Alpha") == -1 && k::moe_topk_norm_parse("1") == -1, "other names are refused");
  CHECK(k::moe_topk_picks(4, 8) == 8 && k::moe_topk_picks(16, 8) == 16 && k::moe_topk_picks(8, 0) == 8 && k::moe_topk_picks(4, 0) == 4, "picks");

  // 5: Config
  {
    q38::Config c;
    c.experts = 256;
    c.topk = 8;
    c.topk_train = 8;
    c.apply_moe_topk(0, 0);
    CHECK(c.topk == 8 && c.norm_k == 0 && c.topk_train == 8, "Config unset: untouched");
    c.apply_moe_topk(16, 1);
    CHECK(c.topk == 16 && c.norm_k == 8 && c.topk_train == 8, "Config 16 + token_alpha: topk 16, norm_k 8 (k_train from the config)");
    c.apply_moe_topk(4, 1);
    CHECK(c.topk == 4 && c.norm_k == 8 && c.topk_train == 8, "Config applied twice: k_train still the checkpoint's");
    c.apply_moe_topk(8, 1);
    CHECK(c.topk == 8 && c.norm_k == 0, "Config r == k_train + token_alpha: the stock route");
    c.apply_moe_topk(0, 0);
    CHECK(c.topk == 8 && c.norm_k == 0, "Config back to unset");
    bool threw = false;
    try {
      c.apply_moe_topk(17, 0);
    } catch (const std::invalid_argument &) {
      threw = true;
    }
    CHECK(threw && c.topk == 8, "Config refuses 17 and stays as it was");
    threw = false;
    try {
      c.apply_moe_topk(0, 1);
    } catch (const std::invalid_argument &) {
      threw = true;
    }
    CHECK(threw, "Config refuses token_alpha without an override");
    q38::Config bare;  // a Config that never went through parse (topk_train 0): k_train taken from topk
    bare.experts = 256;
    bare.topk = 8;
    bare.apply_moe_topk(12, 1);
    CHECK(bare.topk == 12 && bare.norm_k == 8 && bare.topk_train == 8, "Config without topk_train set");
  }

  // 6: the kernels' lane limit
  {
    const std::string src = XENITHIUM_SOURCE_DIR;
    const std::string hdr = read_file(src + "/include/xenithium/kernels/moe/moe.hpp");
    CHECK(hdr.find("inline constexpr int kMoeMaxTopk = 16;") != std::string::npos, "moe.hpp: kMoeMaxTopk is 16");
    CHECK(k::kMoeTopkLanes == 16, "kMoeTopkLanes is 16");
    const std::string rows = read_file(src + "/src/kernels/moe/moe_rows.cpp");
    CHECK(rows.find("s.topk > kLanes") != std::string::npos, "moe_rows.cpp keeps its topk <= lanes check");
    const std::string cpu = read_file(src + "/include/xenithium/kernels/moe/moe_cpu.hpp");
    CHECK(cpu.find("kMoeCpuMax = 320") != std::string::npos, "moe_cpu.hpp: the CPU pool still holds 32 rows x top-10 (a larger k refuses there: Model::setup_moe_cpu)");
  }

  std::printf("%d checks, %d failures\n", g_checks, g_failures);
  return g_failures == 0 ? 0 : 1;
}
