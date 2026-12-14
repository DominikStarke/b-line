// Host-only gate for rows by the drafts' confidence at 9-16 streams and the logit(q) bins:
//   1. the bins: q x10 (default) is the old conf_bin bit for bit; logit(q) x16 equals the replay simulator's (golden table, both
//      sides of every bin edge), clamps, NaN, monotone
//   2. the layout set (conf::wide_layouts) at 9-16 streams on 32 rows equals the simulator's wide layout set (golden table); budget
//      invariants for every stream count and budget: rows <= budget, every stream keeps >= 1 row, b >= b2 >= 1, k < n
//   3. the pick (conf::pick): 80 fixed cases equal the replay simulator's policy over the layout set (golden); the default path: pick ==
//      the loop BatchEngine::conf_layout had before this change, on random inputs (capacity, replays and ms refusals too)
//   4. wide_applies: only 9-16 streams on a 32-row budget with today's depth below 3, DFlash alone, opt-in
//   5. XEN_CONF_EXTRA_MS parse
#include <algorithm>
#include <cmath>
#include <cstdio>
#include <numeric>
#include <random>
#include <set>
#include <tuple>
#include <string>
#include <vector>

#include "xenithium/core/conf_rows.hpp"

namespace {

namespace conf = xenithium::core::conf;

int g_failures = 0;
void expect(bool ok, const std::string &what) {
  if (!ok) {
    std::printf("[FAIL] %s\n", what.c_str());
    ++g_failures;
  }
}
void pass(const char *what) { std::printf("[ok] %s\n", what); }

struct RC {  // StepModel::RowClasses
  int b = 1, k = 0, b2 = 1;
  int rows(int n) const { return k * b + (n - k) * b2; }
};

#include "data/conf_rows_golden.inc"

// BatchEngine::conf_bin as it was before this change
int old_conf_bin(float p, int bins) { return std::clamp(static_cast<int>(p * static_cast<float>(bins)), 0, bins - 1); }

void test_bins() {
  bool same = true;
  for (int i = -50; i <= 1050; ++i) {
    const float p = static_cast<float>(i) / 1000.f;
    same &= conf::bin_of(p, false) == old_conf_bin(p, 10) && conf::bin_q(p, 10) == old_conf_bin(p, 10);
  }
  expect(same, "bins: the default (q x10) is the old conf_bin on -0.05..1.05");
  expect(conf::bins_of(false) == 10 && conf::bins_of(true) == 16 && conf::kBinsMax >= 16, "bins: 10 default, 16 logit, the table holds 16");
  int bad = 0;
  for (const auto &g : kGoldenBins) {
    bad += conf::bin_logit(g.p) != g.logit16 || conf::bin_q(g.p, 10) != g.q10;
    if (conf::bin_logit(g.p) != g.logit16) std::printf("  p=%.9g: logit bin %d, simulator %d\n", static_cast<double>(g.p), conf::bin_logit(g.p), g.logit16);
  }
  expect(bad == 0, "bins: logit(q) x16 and q x10 equal the simulator's on " + std::to_string(sizeof(kGoldenBins) / sizeof(kGoldenBins[0])) + " golden values, both sides of every edge (" + std::to_string(bad) + " differ)");
  expect(conf::bin_logit(0.f) == 0 && conf::bin_logit(1e-9f) == 0 && conf::bin_logit(1.f) == 15 && conf::bin_logit(0.99999f) == 15 && conf::bin_logit(std::nanf("")) == 0, "bins: the ends clamp (0, 1, NaN)");
  int prev = 0;
  bool mono = true;
  for (int i = 0; i <= 100000; ++i) {
    const int b = conf::bin_logit(static_cast<float>(i) / 100000.f);
    mono &= b >= prev && b >= 0 && b < 16;
    prev = b;
  }
  expect(mono && prev == 15, "bins: logit bins are monotone in p and use 0..15");
  // resolution: where q x10 has one bin (0.9..1), logit x16 has several
  std::vector<int> hi;
  for (float p : {0.90f, 0.95f, 0.98f, 0.99f, 0.995f, 0.999f, 0.9999f}) hi.push_back(conf::bin_logit(p));
  expect(std::set<int>(hi.begin(), hi.end()).size() >= 4 && conf::bin_q(0.9f, 10) == conf::bin_q(0.9999f, 10), "bins: q > 0.9 is one q bin but at least 4 logit bins");
  pass("bins math");
}

void test_layout_tables_and_invariants() {
  for (const auto &g : kGoldenLayouts) {
    const auto set = conf::wide_layouts<RC>(g.n, 32);
    bool eq = static_cast<int>(set.size()) == g.count;
    for (int i = 0; eq && i < g.count; ++i) eq = set[static_cast<size_t>(i)].b == g.bkb2[i][0] && set[static_cast<size_t>(i)].k == g.bkb2[i][1] && set[static_cast<size_t>(i)].b2 == g.bkb2[i][2];
    expect(eq, "layouts: " + std::to_string(g.n) + " streams on 32 rows equal the simulator's wide layout set (" + std::to_string(set.size()) + " vs " + std::to_string(g.count) + ")");
  }
  int checked = 0;
  for (const int budget : {4, 8, 16, 32, 64, 128})
    for (int n = 0; n <= 70; ++n) {
      const auto set = conf::wide_layouts<RC>(n, budget);
      if (n < 2 || n > budget) expect(set.empty(), "layouts: none for " + std::to_string(n) + " streams on " + std::to_string(budget) + " rows");
      for (size_t i = 0; i < set.size(); ++i) {
        const RC &L = set[i];
        const std::string at = " (" + std::to_string(n) + " streams, " + std::to_string(budget) + " rows, layout " + std::to_string(L.b) + "/" + std::to_string(L.k) + "/" + std::to_string(L.b2) + ")";
        expect(L.rows(n) <= budget, "layouts: rows within the step's rows" + at);
        expect(L.b2 >= 1 && L.b >= L.b2 && L.k >= 1 && L.k <= n, "layouts: every stream keeps its anchor row, b >= b2 >= 1, 1 <= k <= n" + at);
        expect(L.k < n || L.b == L.b2, "layouts: all streams on b rows only as the uniform layout" + at);
        if (i > 0) {
          const RC &P = set[i - 1];
          expect(std::tie(P.b, P.b2, P.k) < std::tie(L.b, L.b2, L.k), "layouts: strictly ordered b, b2, k (no duplicates)" + at);
        }
        ++checked;
      }
    }
  expect(checked > 500, "layouts: invariants checked on " + std::to_string(checked) + " layouts");
  // today's n x 2 is in every wide set (9-16 streams), and nothing takes more rows than the 32
  for (int n = 9; n <= 16; ++n) {
    const auto set = conf::wide_layouts<RC>(n, 32);
    bool today = false;
    for (const auto &L : set) today |= L.b == 2 && L.k == n && L.b2 == 2;
    expect(today, "layouts: today's " + std::to_string(n) + " x 2 is in the set");
  }
  pass("layout tables and row-budget invariants");
}

// BatchEngine::conf_layout's loop as it was before this change (the default path), over the same inputs
bool old_pick(const std::vector<RC> &set, int N, const std::vector<std::vector<double>> &val, const std::vector<int> &capacity_rows, auto &&ms_of, auto &&replays, std::vector<int> &rr) {
  auto value = [&](int k, int rows) { return val[static_cast<size_t>(k)][static_cast<size_t>(rows)]; };
  double best = -1;
  std::vector<int> best_rr, cand(static_cast<size_t>(N)), ord(static_cast<size_t>(N)), slots, rows;
  for (const RC &L : set) {
    if (L.k < 0 || L.k > N || L.b2 < 1 || L.b < L.b2) continue;
    const double ms = ms_of(L);
    if (ms <= 0) continue;
    std::iota(ord.begin(), ord.end(), 0);
    std::stable_sort(ord.begin(), ord.end(), [&](int x, int y) { return value(x, L.b) - value(x, L.b2) > value(y, L.b) - value(y, L.b2); });
    double tok = 0;
    bool fits = true;
    for (int i = 0; i < N && fits; ++i) {
      const int k = ord[static_cast<size_t>(i)], r = i < L.k ? L.b : L.b2;
      cand[static_cast<size_t>(k)] = r;
      tok += value(k, r);
      fits = r <= capacity_rows[static_cast<size_t>(k)];
    }
    if (!fits) continue;
    slots.clear(), rows.clear();
    for (const bool wide : {true, false})
      for (int k = 0; k < N; ++k)
        if ((cand[static_cast<size_t>(k)] == L.b) == wide) slots.push_back(k), rows.push_back(cand[static_cast<size_t>(k)]);
    if (!replays(slots, rows)) continue;
    if (tok / ms > best * (1 + 1e-9)) best = tok / ms, best_rr = cand;
  }
  if (best < 0) return false;
  rr = std::move(best_rr);
  return true;
}

void test_pick() {
  int bad = 0;
  for (const auto &g : kGoldenPicks) {
    const int n = g.n;
    const auto set = conf::wide_layouts<RC>(n, 32);
    auto value = [&](int k, int rows) {  // 1 + the running product of the stream's conditional acceptances
      double e = 1, run = 1;
      for (int j = 0; j < rows - 1 && j < 3; ++j) run *= g.c[k][j], e += run;
      return e;
    };
    std::vector<int> rr;
    const bool ok = conf::pick(
        set, n, value, [&](const RC &L) { return 11.43 + 0.3283 * L.rows(n) + g.extra_ms; }, [](int, int) { return true; }, [](const std::vector<int> &, const RC &) { return true; }, rr);
    bool eq = ok && static_cast<int>(rr.size()) == n;
    int rows = 0;
    for (int i = 0; eq && i < n; ++i) eq = rr[static_cast<size_t>(i)] == g.rr[i], rows += rr[static_cast<size_t>(i)];
    if (ok) {
      expect(rows <= 32, "pick: rows within 32");
      for (int r : rr) expect(r >= 1, "pick: every stream keeps at least its anchor row");
    }
    bad += !eq;
  }
  expect(bad == 0, "pick: 80 golden cases (9-16 streams, +0 / 0.5 / 1.6 ms) equal the simulator's policy over the wide layout set (" + std::to_string(bad) + " differ)");
  // the default path: today's layout sets (7-8 streams on 32 rows: n x 4 and k x 4 + rest x 2 for k = n/2-1..n/2+2) with
  // random values, capacities, refusals: the same rr as the pre-change loop
  std::mt19937 rng(588);
  std::uniform_real_distribution<double> U(0.0, 1.0);
  int compared = 0, taken = 0;
  for (int t = 0; t < 4000; ++t) {
    const int n = 2 + static_cast<int>(rng() % 14);
    std::vector<RC> set;
    if (t % 2 == 0) {
      set.push_back({.b = 4, .k = n, .b2 = 4});
      for (int k = n / 2 - 1; k <= n / 2 + 2; ++k)
        if (k >= 1 && k < n) set.push_back({.b = 4, .k = k, .b2 = 2});
    } else {
      set = conf::wide_layouts<RC>(n, 8 + static_cast<int>(rng() % 60));
    }
    std::vector<std::vector<double>> val(static_cast<size_t>(n), std::vector<double>(6));
    for (auto &v : val) {
      double run = 1, e = 1;
      v[0] = 0, v[1] = 1;
      for (int r = 2; r <= 5; ++r) run *= 0.3 + 0.69 * U(rng), e += run, v[static_cast<size_t>(r)] = e;
    }
    std::vector<int> cap(static_cast<size_t>(n), 100);
    if (t % 5 == 0)
      for (int &c : cap) c = 1 + static_cast<int>(rng() % 6);
    const int refuse = static_cast<int>(rng() % 4);  // replays refuses layouts whose first segment count is a multiple of 3 ...
    auto ms_of = [&](const RC &L) { return L.b2 == 3 && refuse == 0 ? -1.0 : 10.0 + 0.3 * L.rows(n); };
    auto replays = [&](const std::vector<int> &, const std::vector<int> &rows) { return refuse != 1 || static_cast<int>(rows.size()) % 3 != 0 || rows[0] != 4; };
    std::vector<int> r_old(static_cast<size_t>(n), -7), r_new(static_cast<size_t>(n), -7);
    const bool o = old_pick(set, n, val, cap, ms_of, replays, r_old);
    const bool w = conf::pick(
        set, n, [&](int k, int rows) { return val[static_cast<size_t>(k)][static_cast<size_t>(rows)]; }, ms_of, [&](int k, int r) { return r <= cap[static_cast<size_t>(k)]; },
        [&](const std::vector<int> &cand, const RC &L) {
          std::vector<int> slots, rows;
          for (const bool wide : {true, false})
            for (int k = 0; k < n; ++k)
              if ((cand[static_cast<size_t>(k)] == L.b) == wide) slots.push_back(k), rows.push_back(cand[static_cast<size_t>(k)]);
          return replays(slots, rows);
        },
        r_new);
    ++compared;
    taken += o;
    if (o != w || r_old != r_new) {
      expect(false, "default path: conf::pick differs from the old conf_layout loop at case " + std::to_string(t));
      break;
    }
  }
  expect(compared == 4000 && taken > 2000, "default path: conf::pick == the pre-change loop on 4000 random cases (" + std::to_string(taken) + " took a layout)");
  pass("pick == simulator policy; default path unchanged");
}

void test_applies_and_env() {
  using conf::wide_applies;
  int on = 0;
  for (int n = 0; n <= 70; ++n) {
    const bool a = wide_applies(true, true, n, 32, 32 / std::max(1, n) - 1, 7, 8);
    on += a;
    expect(a == (n >= 9 && n <= 16), "applies: 9-16 streams only (" + std::to_string(n) + ")");
  }
  expect(on == 8, "applies: 8 stream counts");
  expect(!wide_applies(false, true, 12, 32, 1, 7, 8), "applies: off without the opt-in");
  expect(!wide_applies(true, false, 12, 32, 1, 7, 8), "applies: off with the MTP drafter at this count / no DFlash");
  expect(!wide_applies(true, true, 12, 64, 1, 7, 8) && !wide_applies(true, true, 12, 16, 1, 7, 8) && !wide_applies(true, true, 12, 128, 1, 7, 8), "applies: only the 32-row budget");
  expect(!wide_applies(true, true, 12, 32, 3, 7, 8), "applies: not where today's depth already is 3");
  expect(!wide_applies(true, true, 12, 32, 1, 2, 8) && !wide_applies(true, true, 12, 32, 1, 7, 3), "applies: not where the depth cap or the segment limit forbid a 4-row block");
  expect(conf::parse_extra_ms(nullptr, 0.5) == 0.5 && conf::parse_extra_ms("", 0.5) == 0.5 && conf::parse_extra_ms("1.6", 0.5) == 1.6 && conf::parse_extra_ms("0", 0.5) == 0.0 &&
             conf::parse_extra_ms("x", 0.5) == 0.5 && conf::parse_extra_ms("-1", 0.5) == 0.5 && conf::parse_extra_ms("21", 0.5) == 0.5 && conf::parse_extra_ms("1.6ms", 0.5) == 0.5,
         "env: XEN_CONF_EXTRA_MS parse (unset / empty / bad / out of range = the default)");
  pass("wide_applies and env parse");
}

}  // namespace

int main() {
  test_bins();
  test_layout_tables_and_invariants();
  test_pick();
  test_applies_and_env();
  std::printf("%s (%d failures)\n", g_failures ? "FAIL" : "PASS", g_failures);
  return g_failures ? 1 : 0;
}
