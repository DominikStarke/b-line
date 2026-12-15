// Host gate for the qwen38 exact prompt-read switches on two cards
// (include/xenithium/arch/qwen38/pf_exact.hpp), no GPU. The bits themselves are a card gate (xenithium-probe model
// --pf-exact-gate); this one checks the host decisions:
//  - the env parse: unset / empty / "0" = off, the ranges, a bad value refused
//  - what applies: one and four cards never (four keep their own rules), two with expert TP; OWNER_TP2 1 without the GDN
//    owner buffers runs as 2; the select by owner needs the lanes and its flag lines; lanes / MoE calls only with lanes
//  - the lane count: with every switch off it is the four-card rule exactly (two cards: 0), with OWNER_TP2 two cards get
//    the four-card thresholds, the lane cap applies on two cards only; diagnostics, one card, no TP or < 128 rows: none
//  - the lane cuts (moved out of Model::pf_start unchanged): the same cuts as before for every start position and size;
//    each lane >= 128 rows, cut positions on 64-token bounds, the cuts cover the call in order
//  - the MoE calls per lane set, the shared-own gate, the select-by-owner gate
//  - XEN_PF_ROUTE_OWNER_TP2: parsed, applies only with OWNER_TP2 on two cards and W4A16 prompt experts, and
//    the per-call gate (pf_route_owner_bf16) only in a call by owner that the W4A8 blocks do not route already
// Copyright 2026 nxtlvltech. Added for an unofficial Qwen4-35B-A3B / Arc Pro B70 port of Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <map>
#include <stdexcept>
#include <string>
#include <vector>

#include "xenithium/arch/qwen38/pf_exact.hpp"

namespace q38 = xenithium::arch::qwen38;
namespace {
int g_failures = 0;
void expect(bool ok, const std::string &what) {
  if (!ok) std::printf("[FAIL] %s\n", what.c_str());
  if (!ok) ++g_failures;
}
void pass(const std::string &what) { std::printf("[PASS] %s\n", what.c_str()); }

// the rules as they stood before these switches (Model::pf_lane_count, Model::pf_start), for the "unchanged" checks
int old_lanes(int cards, bool tp, bool whole_state, int m) {
  if (cards != 4 || !tp || whole_state || m < 128) return 0;
  return m < 640 ? 1 : m < 2048 ? 2 : 4;
}
std::vector<int> old_cuts(int64_t pos0, int m, int lanes) {
  std::vector<int> cuts{0};
  for (int j = 1; j < lanes; ++j) {
    const int64_t pos = (pos0 + static_cast<int64_t>(m) * j / lanes) / 64 * 64;
    const int r = static_cast<int>(pos - pos0);
    if (r - cuts.back() >= 128 && m - r >= 128) cuts.push_back(r);
  }
  cuts.push_back(m);
  return cuts;
}
int old_moe_lanes(int lanes, int m) { return m < 2560 ? lanes : (lanes + 1) / 2; }

q38::PfExact parse(const std::map<std::string, std::string> &env) {
  return q38::pf_exact_parse([&](const char *n) -> const char * {
    auto it = env.find(n);
    if (it == env.end() || it->second.empty() || it->second == "0") return nullptr;  // util::env_value
    return it->second.c_str();
  });
}

void test_parse() {
  expect(parse({}) == q38::PfExact{}, "parse: nothing set = every switch off");
  expect(parse({{"XEN_PF_SHARED_OWN", ""}, {"XEN_PF_OWNER_TP2", "0"}}) == q38::PfExact{}, "parse: empty and 0 = off");
  const q38::PfExact x = parse({{"XEN_PF_SHARED_OWN", "1"}, {"XEN_PF_OWNER_TP2", "2"}, {"XEN_PF_SEL_OWNER_TP2", "1"}, {"XEN_PF_OWNER_TP2_LANES", "3"},
                                {"XEN_PF_OWNER_TP2_MOE", "1"}});
  expect(x.shared_own && x.owner_tp2 == 2 && x.sel_owner_tp2 && x.owner_lanes == 3 && x.moe_calls == 1 && !x.route_owner, "parse: every switch read");
  expect(parse({{"XEN_PF_ROUTE_OWNER_TP2", "1"}}).route_owner && !parse({{"XEN_PF_ROUTE_OWNER_TP2", "0"}}).route_owner, "parse: XEN_PF_ROUTE_OWNER_TP2");
  for (const auto &[k, v] : std::map<std::string, std::string>{{"XEN_PF_SHARED_OWN", "2"}, {"XEN_PF_OWNER_TP2", "3"}, {"XEN_PF_OWNER_TP2", "yes"},
                                                               {"XEN_PF_OWNER_TP2_LANES", "5"}, {"XEN_PF_OWNER_TP2_MOE", "-1"}, {"XEN_PF_SEL_OWNER_TP2", "1x"},
                                                               {"XEN_PF_ROUTE_OWNER_TP2", "2"}}) {
    bool threw = false;
    try {
      parse({{k, v}});
    } catch (const std::invalid_argument &) {
      threw = true;
    }
    expect(threw, "parse: " + k + "=" + v + " refused");
  }
  pass("env parse (off values, ranges, refusals)");
}

void test_effective() {
  q38::PfExact all;
  all.shared_own = true, all.owner_tp2 = 1, all.sel_owner_tp2 = true, all.owner_lanes = 2, all.moe_calls = 1;
  for (int cards : {1, 4}) expect(q38::pf_exact_effective(all, cards, true, true, true) == q38::PfExact{}, "effective: " + std::to_string(cards) + " card(s): nothing");
  expect(q38::pf_exact_effective(all, 2, false, true, true) == q38::PfExact{}, "effective: two cards without expert TP: nothing");
  expect(q38::pf_exact_effective(all, 2, true, true, true) == all, "effective: two cards with every buffer: as asked");
  const q38::PfExact no_gdn = q38::pf_exact_effective(all, 2, true, false, true);
  expect(no_gdn.owner_tp2 == 2 && no_gdn.sel_owner_tp2 && no_gdn.shared_own, "effective: OWNER_TP2 1 without the GDN owner buffers runs as 2");
  expect(!q38::pf_exact_effective(all, 2, true, true, false).sel_owner_tp2, "effective: no select by owner without its flag lines");
  q38::PfExact no_lanes = all;
  no_lanes.owner_tp2 = 0;
  const q38::PfExact e = q38::pf_exact_effective(no_lanes, 2, true, true, true);
  expect(e.shared_own && e.owner_tp2 == 0 && !e.sel_owner_tp2 && e.owner_lanes == 0 && e.moe_calls == 0, "effective: lanes, MoE calls and select need OWNER_TP2");
  // XEN_P2P_MODE=host with the prompt switches on two cards (issue #12): the selection's flag lines must be built, the host-staged
  // setup once skipped them for two cards and the first prompt threw "pair_split_share: rows / buffer sets"
  {
    const q38::PfExact want = parse({{"XEN_PF_OWNER_TP2", "1"}, {"XEN_PF_SEL_OWNER_TP2", "1"}, {"XEN_PF_ROUTE_OWNER_TP2", "1"}});
    const bool sel_bufs = want.owner_tp2 != 0 && want.sel_owner_tp2;  // (Model::pf_init: nc_ == 2 && tp && this)
    expect(sel_bufs && q38::pf_sel_lines_needed(2, sel_bufs), "host mode + the four switches, two cards: the selection's flag lines are built");
    expect(!q38::pf_sel_lines_needed(2, false), "two cards, select by owner off: no selection lines");
    expect(q38::pf_sel_lines_needed(4, false) && q38::pf_sel_lines_needed(4, true), "four cards: always");
    expect(!q38::pf_sel_lines_needed(1, true), "one card: never");
  }
  // the routing by owner
  q38::PfExact r = all;
  r.route_owner = true;
  expect(q38::pf_exact_effective(r, 2, true, true, true) == r && q38::pf_exact_effective(r, 2, true, true, true, true) == r, "effective: ROUTE with OWNER_TP2 on two cards, W4A16: as asked");
  expect(!q38::pf_exact_effective(r, 2, true, true, true, false).route_owner, "effective: no ROUTE with W4A8 prompt experts");
  for (int cards : {1, 4}) expect(q38::pf_exact_effective(r, cards, true, true, true) == q38::PfExact{}, "effective ROUTE: " + std::to_string(cards) + " card(s): nothing");
  q38::PfExact r_only;
  r_only.route_owner = true;
  expect(q38::pf_exact_effective(r_only, 2, true, true, true) == q38::PfExact{}, "effective: ROUTE alone (no OWNER_TP2) is off");
  q38::PfExact r_gdn = r;
  r_gdn.owner_tp2 = 1;
  const q38::PfExact rg = q38::pf_exact_effective(r_gdn, 2, true, false, false);
  expect(rg.route_owner && rg.owner_tp2 == 2 && !rg.sel_owner_tp2, "effective: ROUTE keeps with OWNER_TP2 run as 2 and without the select's lines");
  pass("what applies per load");
}

void test_lanes() {
  const q38::PfLaneRule r;
  const q38::PfExact off;
  int checked = 0;
  for (int cards : {1, 2, 4})
    for (bool tp : {false, true})
      for (bool ws : {false, true})
        for (int m = 1; m <= 9000; m += (m < 2100 ? 1 : 37)) {
          expect(q38::pf_owner_lanes(r, cards, tp, ws, m, off) == old_lanes(cards, tp, ws, m), "lanes off: the old rule at cards " + std::to_string(cards) + ", m " + std::to_string(m));
          ++checked;
        }
  q38::PfExact on;
  on.owner_tp2 = 2;
  for (int m = 1; m <= 9000; m += 7) {
    expect(q38::pf_owner_lanes(r, 2, true, false, m, on) == old_lanes(4, true, false, m), "lanes OWNER_TP2: the four-card thresholds at m " + std::to_string(m));
    expect(q38::pf_owner_lanes(r, 2, true, true, m, on) == 0 && q38::pf_owner_lanes(r, 2, false, false, m, on) == 0 && q38::pf_owner_lanes(r, 1, true, false, m, on) == 0,
           "lanes OWNER_TP2: none with a whole-state diagnostic, without TP, on one card");
    expect(q38::pf_owner_lanes(r, 4, true, false, m, on) == old_lanes(4, true, false, m), "lanes OWNER_TP2: four cards unchanged");
  }
  for (int cap = 1; cap <= 4; ++cap) {
    q38::PfExact c = on;
    c.owner_lanes = cap;
    for (int m = 128; m <= 9000; m += 13)
      expect(q38::pf_owner_lanes(r, 2, true, false, m, c) == std::min(cap, old_lanes(4, true, false, m)),
             "lanes OWNER_TP2_LANES " + std::to_string(cap) + " caps the four-card rule on two cards (never raises it), m " + std::to_string(m));
    expect(q38::pf_owner_lanes(r, 2, true, false, 100, c) == 0, "lanes cap: still none under 128 rows");
    expect(q38::pf_owner_lanes(r, 4, true, false, 4096, c) == 4, "lanes cap: four cards keep their rule");
  }
  pass("lane counts (" + std::to_string(checked) + " off cases = the old rule; OWNER_TP2 thresholds, cap never raises)");
}

void test_cuts() {
  const q38::PfLaneRule r;
  int checked = 0;
  for (int64_t pos0 : {0LL, 1LL, 3LL, 63LL, 64LL, 65LL, 127LL, 130LL, 2047LL, 4096LL, 12345LL, 1000003LL})
    for (int m = 128; m <= 8192; m += (m < 1200 ? 3 : 61))
      for (int lanes = 1; lanes <= 4; ++lanes) {
        const std::vector<int> c = q38::pf_lane_cuts(r, pos0, m, lanes);
        const std::string at = " (pos0 " + std::to_string(pos0) + ", m " + std::to_string(m) + ", lanes " + std::to_string(lanes) + ")";
        expect(c == old_cuts(pos0, m, lanes), "cuts: as Model::pf_start placed them" + at);
        bool ok = c.size() >= 2 && c.front() == 0 && c.back() == m && static_cast<int>(c.size()) - 1 <= lanes;
        for (size_t j = 1; ok && j < c.size(); ++j) ok = c[j] - c[j - 1] >= r.owner_min_rows;
        for (size_t j = 1; ok && j + 1 < c.size(); ++j) ok = (pos0 + c[j]) % r.lane_align == 0;
        expect(ok, "cuts: cover the call in order, lanes >= 128 rows, inner cuts on 64-token positions" + at);
        ++checked;
      }
  pass("lane cuts (" + std::to_string(checked) + " cases)");
}

void test_moe_and_gates() {
  const q38::PfLaneRule r;
  q38::PfExact on;
  on.owner_tp2 = 1;
  for (int lanes = 1; lanes <= 4; ++lanes)
    for (int m : {128, 700, 2559, 2560, 4096, 8192}) {
      expect(q38::pf_moe_lanes(r, 4, lanes, m, on) == old_moe_lanes(lanes, m) && q38::pf_moe_lanes(r, 2, lanes, m, q38::PfExact{}) == old_moe_lanes(lanes, m),
             "moe lanes: four cards and switches off as before");
      expect(q38::pf_moe_lanes(r, 2, lanes, m, on) == old_moe_lanes(lanes, m), "moe lanes: OWNER_TP2 auto = the four-card rule");
      q38::PfExact one = on, two = on;
      one.moe_calls = 1, two.moe_calls = 2;
      expect(q38::pf_moe_lanes(r, 2, lanes, m, one) == lanes && q38::pf_moe_lanes(r, 2, lanes, m, two) == (lanes + 1) / 2, "moe lanes: OWNER_TP2_MOE 1 / 2");
    }
  q38::PfExact so;
  so.shared_own = true;
  expect(q38::pf_shared_own_rows(so, 2, true, false, false), "shared own: two cards, a split send");
  expect(!q38::pf_shared_own_rows(q38::PfExact{}, 2, true, false, false), "shared own: off by default");
  expect(!q38::pf_shared_own_rows(so, 2, false, false, false) && !q38::pf_shared_own_rows(so, 4, true, false, false) && !q38::pf_shared_own_rows(so, 1, true, false, false),
         "shared own: not without the send, not on four or one card");
  expect(!q38::pf_shared_own_rows(so, 2, true, true, false) && !q38::pf_shared_own_rows(so, 2, true, false, true), "shared own: not in lanes (own rule), not with a calibration");
  q38::PfExact sel = on;
  sel.sel_owner_tp2 = true;
  expect(q38::pf_sel_by_owner(r, 4, q38::PfExact{}) && !q38::pf_sel_by_owner(r, 2, on) && q38::pf_sel_by_owner(r, 2, sel) && !q38::pf_sel_by_owner(r, 1, sel),
         "select by owner: four cards always, two with the switch, never one");
  // the per-call routing gate, every combination: four cards route the bf16-activation experts by owner by default
  // (lanes, not W4A8, not routed by the W4A8 blocks); two cards need route_owner + OWNER_TP2; one card never
  int combos = 0;
  for (bool ro : {false, true})
    for (int ow : {0, 1, 2})
      for (int cards : {1, 2, 4})
        for (bool lanes : {false, true})
          for (bool a8 : {false, true})
            for (bool routed : {false, true}) {
              q38::PfExact x;
              x.route_owner = ro, x.owner_tp2 = ow;
              const bool want = lanes && !a8 && !routed && (cards == 4 || (ro && ow != 0 && cards == 2));
              expect(q38::pf_route_owner_bf16(x, cards, lanes, a8, routed) == want, "route gate: route " + std::to_string(ro) + " owner " + std::to_string(ow) + " cards " +
                                                                                     std::to_string(cards) + " lanes " + std::to_string(lanes) + " a8 " +
                                                                                     std::to_string(a8) + " routed " + std::to_string(routed));
              ++combos;
            }
  expect(!q38::pf_route_owner_bf16(q38::PfExact{}, 2, true, false, false) && q38::pf_route_owner_bf16(q38::PfExact{}, 4, true, false, false),
         "route gate: off by default on two cards, on by default on four (bf16-activation experts)");
  expect(!q38::pf_route_owner_bf16(q38::PfExact{}, 4, true, false, false, false) && !q38::pf_route_owner_bf16(q38::PfExact{}, 4, true, false, true, false) &&
             q38::pf_route_owner_bf16(q38::PfExact{}, 4, true, true, false, false) == false,
         "route gate: four cards off with four_cards false (XEN_PF_ROUTE_OWNER_TP2=0), W4A8 stays with its blocks");
  {
    const auto raw = [](const char *v) { return [v](const char *) { return v; }; };
    expect(q38::pf_route_owner_four_parse([](const char *) { return static_cast<const char *>(nullptr); }) &&
               q38::pf_route_owner_four_parse(raw("")) && q38::pf_route_owner_four_parse(raw("1")),
           "route owner four cards: unset / empty / 1 = on");
    bool off = false, bad = true;
    if (!q38::pf_route_owner_four_parse(raw("0"))) off = true;
    for (const char *v : {"2", "on", "off", "x"})
      try {
        (void)q38::pf_route_owner_four_parse(raw(v));
        bad = false;
      } catch (const std::invalid_argument &) {
      }
    expect(off && bad, "route owner four cards: 0 = off, anything else refused");
  }
  // XEN_PF_MOE_TWO_CALL_ROWS: 0 / empty = the default, 1..65536 parsed, anything else refused; above a chunk's rows
  // keeps the MoE one call
  const auto nget = [](const char *v) { return [v](const char *) { return v; }; };
  q38::PfLaneRule rone = r, rtwo = r;
  expect(q38::pf_moe_two_call_rows_parse([](const char *) { return static_cast<const char *>(nullptr); }) == 0 &&
             q38::pf_moe_two_call_rows_parse(nget("8192")) == 8192 && q38::pf_moe_two_call_rows_parse(nget("1")) == 1,
         "moe two-call rows: empty = default (0), 8192 and 1 parsed");
  {
    bool bad = true;
    for (const char *v : {"0", "-1", "70000", "x", "4096x"})
      try {
        (void)q38::pf_moe_two_call_rows_parse(nget(v));
        bad = false;
      } catch (const std::invalid_argument &) {
      }
    expect(bad, "moe two-call rows: 0, negative, past 65536 and non-numbers refused");
  }
  rone.moe_two_call_rows = 8192;
  rtwo.moe_two_call_rows = 2560;
  expect(q38::pf_moe_lanes(rone, 4, 4, 4096, on) == 4 && q38::pf_moe_lanes(rone, 4, 4, 8192, on) == 2 &&
             q38::pf_moe_lanes(rtwo, 4, 4, 4096, on) == 2 && q38::pf_moe_lanes(rone, 4, 4, 2559, on) == 4,
         "moe two-call rows: 8192 keeps a 4096-row chunk one call, splits 8192; 2560 splits 4096");
  pass("MoE calls per lane set, shared-own, select-by-owner and route-by-owner gates (" + std::to_string(combos) + " route cases)");
}
}  // namespace

int main() {
  test_parse();
  test_effective();
  test_lanes();
  test_cuts();
  test_moe_and_gates();
  std::printf(g_failures ? "FAILED: %d failure(s)\n" : "ALL PASS\n", g_failures);
  return g_failures ? 1 : 0;
}
