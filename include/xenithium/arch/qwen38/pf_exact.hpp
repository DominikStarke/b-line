// qwen38: exact prompt-read switches for TWO cards (header only, no SYCL, host-testable).
//
// Each switch keeps every bit of the prompt's rows (the same logits, the same states as with it off): it moves work
// between the cards or drops work whose result no card reads; it changes no kernel's arithmetic. All default off.
//
//   XEN_PF_SHARED_OWN=1        A split prompt call (>= kPairSplitSendMinRows rows, two cards, not by owner) runs the MoE's
//                              shared expert on the card's own rows only. The split sum adds the shared term on the row's
//                              owner only (pair_split_finish reads PairSplitAdd at the owner's rows), so the peer's copy of
//                              those rows was never read (MoeRowsWire::shared_own_rows; the lanes below already do this).
//   XEN_PF_OWNER_TP2=1|2       A prompt call's rows by owner (prefill.cpp "a prefill call's rows by owner") on two cards as
//                              on four: each row's residual mixers, PLE block and shared expert on one card, the
//                              mixers' outputs shared, the sums left with the owner, the call's rows in lanes (a card
//                              computes one lane while another lane's copies are on the link). 1 = also the GDN layers'
//                              input by owner (int8 rows + every card's a | b dots, as four cards; needs the W8A8-row
//                              trunk and buffers set up at load); 2 = the GDN input shared as bf16 rows.
//   XEN_PF_OWNER_TP2_LANES=N   (with OWNER_TP2) at most N lanes (1..4; 0 = by the call's rows, as four cards).
//   XEN_PF_OWNER_TP2_MOE=N     (with OWNER_TP2) the MoE as N calls over the lanes (1 or 2; 0 = as four cards: one call
//                              under kPfMoeTwoCallRows rows, else two). A row's MoE bits do not depend on the call.
//   XEN_PF_SEL_OWNER_TP2=1     (with OWNER_TP2) the QSA indexer's score + select of a lane on its owner rows only, the
//                              selections shared (a row's top-512 depends on its own scores only), as four cards.
//   XEN_PF_ROUTE_OWNER_TP2=1   (with OWNER_TP2, W4A16 experts) the MoE router GEMM and top-k of a lane on its
//                              owner rows only (kernels::moe_rows_route), the top-k ids and weights shared with the bf16
//                              MoE input rows, and moe_rows skips its router and top-k (MoeRowsWire::routed). Under
//                              OWNER_TP2 alone every card routes every row of every MoE call (the W4A8 blocks that route
//                              by owner run 160 / 320 columns per card, Qwen4 at TP2 has 256). A row's logits are its own
//                              pf_dense row (the engine's bodies: a row's sum does not depend on the rows beside it; the
//                              router is bf16), its top-k a sub-group of its own: the same ids, weights and shared gate.
//                              The shared gate stays with the owner, which alone adds the shared term (shared_own_rows).
//                              Not with --prefill-moe w4a8 (its x quantiser would have to be shared too): off there.
//                              On four cards, rows by owner is the default path and the bf16-activation experts (w8r1,
//                              or int4 with --prefill-moe w4a16) route by owner by default; XEN_PF_ROUTE_OWNER_TP2=0
//                              turns that off on four cards too (only an explicit 0; unset/1 = on).
// Copyright 2026 nxtlvltech. Added for an unofficial Qwen4-35B-A3B / Arc Pro B70 port of Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#pragma once

#include <algorithm>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <stdexcept>
#include <string>
#include <vector>

namespace xenithium::arch::qwen38 {

struct PfExact {
  bool shared_own = false;     // XEN_PF_SHARED_OWN
  int owner_tp2 = 0;           // XEN_PF_OWNER_TP2: 0 off, 1 lanes + GDN inputs by owner, 2 lanes (bf16 GDN input shares)
  bool sel_owner_tp2 = false;  // XEN_PF_SEL_OWNER_TP2
  int owner_lanes = 0;         // XEN_PF_OWNER_TP2_LANES: 0 auto, 1..4
  int moe_calls = 0;           // XEN_PF_OWNER_TP2_MOE: 0 auto, 1 or 2
  bool route_owner = false;    // XEN_PF_ROUTE_OWNER_TP2
  bool any() const { return shared_own || owner_tp2 != 0; }
  bool operator==(const PfExact &) const = default;
};

// What the switches did (Model::prefill_exact_stats): prompt calls (chunks) by owner on two cards, calls whose shared
// expert ran on the own rows (without lanes), lanes whose QSA select ran by owner rows on two cards, calls whose MoE
// router + top-k ran by owner rows on two cards.
struct PfExactStats {
  int64_t owner_calls = 0, shared_own_calls = 0, sel_owner_lanes = 0, route_owner_calls = 0;
};

// The lane rule's constants (model.hpp kPf*), passed in so the host test needs no model header.
struct PfLaneRule {
  int max_cards = 4;            // kMaxCards: the four-card path is by owner without any switch
  int owner_min_rows = 128;     // kPfOwnerMinRows
  int two_lane_rows = 640;      // kPfTwoLaneRows
  int four_lane_rows = 2048;    // kPfFourLaneRows
  int lanes_max = 4;            // kPfLanesMax
  int moe_two_call_rows = 2560; // kPfMoeTwoCallRows
  int lane_align = 64;          // kPfLaneAlign
};

// The switches from the environment: get(name) = the value, or null when unset, empty or "0" (util::env_value).
// A value out of range throws (a typo must not run a silently different setup).
template <class Get>
PfExact pf_exact_parse(Get get) {
  auto num = [&](const char *name, int lo, int hi) {
    const char *v = get(name);
    if (v == nullptr) return 0;
    char *end = nullptr;
    const long n = std::strtol(v, &end, 10);
    if (end == v || *end != '\0' || n < lo || n > hi)
      throw std::invalid_argument(std::string("qwen38 model: ") + name + "=" + v + ": takes " + std::to_string(lo) + ".." + std::to_string(hi));
    return static_cast<int>(n);
  };
  PfExact x;
  x.shared_own = num("XEN_PF_SHARED_OWN", 0, 1) == 1;
  x.owner_tp2 = num("XEN_PF_OWNER_TP2", 0, 2);
  x.sel_owner_tp2 = num("XEN_PF_SEL_OWNER_TP2", 0, 1) == 1;
  x.owner_lanes = num("XEN_PF_OWNER_TP2_LANES", 0, 4);
  x.moe_calls = num("XEN_PF_OWNER_TP2_MOE", 0, 2);
  x.route_owner = num("XEN_PF_ROUTE_OWNER_TP2", 0, 1) == 1;
  return x;
}

// What applies on a load: two cards with expert TP only (one card has no sums; four cards are by owner already and
// keep their own rules); OWNER_TP2 1 without the GDN owner buffers runs as 2; the select by owner needs the lanes and
// its flag lines; the lane and MoE call counts only with the lanes; the routing by owner needs the lanes
// and W4A16 prompt experts (route_bf16: not --prefill-moe w4a8).
inline PfExact pf_exact_effective(const PfExact &want, int cards, bool tp, bool gdn_bufs, bool sel_bufs, bool route_bf16 = true) {
  PfExact x;
  if (cards != 2 || !tp) return x;
  x.shared_own = want.shared_own;
  x.owner_tp2 = std::clamp(want.owner_tp2, 0, 2);
  if (x.owner_tp2 == 1 && !gdn_bufs) x.owner_tp2 = 2;
  if (x.owner_tp2 != 0) {
    x.sel_owner_tp2 = want.sel_owner_tp2 && sel_bufs;
    x.owner_lanes = std::clamp(want.owner_lanes, 0, 4);
    x.moe_calls = std::clamp(want.moe_calls, 0, 2);
    x.route_owner = want.route_owner && route_bf16;
  }
  return x;
}

// The lanes of a prompt call of m rows by owner; 0 = every card holds every row (the path without lanes).
// whole_state: a diagnostic that reads a card's whole chunk state mid-call (trace, calibration, profile modes 1 / 2).
inline int pf_owner_lanes(const PfLaneRule &r, int cards, bool tp, bool whole_state, int m, const PfExact &x) {
  const bool four = cards == r.max_cards;
  const bool two = cards == 2 && x.owner_tp2 != 0;
  if ((!four && !two) || !tp || whole_state || m < r.owner_min_rows) return 0;
  const int lanes = m < r.two_lane_rows ? 1 : m < r.four_lane_rows ? 2 : r.lanes_max;
  return two && x.owner_lanes > 0 ? std::min(lanes, x.owner_lanes) : lanes;  // OWNER_TP2_LANES caps, never raises
}

// The lanes' first rows and the call's end (cuts[j] .. cuts[j + 1] = lane j): a lane ends where a call may end and keep
// every bit, at a position that is a multiple of lane_align, at least owner_min_rows rows from the lane's start and from
// the call's end (a live resume's call starts at any position, so the cuts are placed by position, not by row). May give
// fewer lanes than asked.
inline std::vector<int> pf_lane_cuts(const PfLaneRule &r, int64_t pos0, int m, int lanes) {
  std::vector<int> cuts{0};
  for (int j = 1; j < lanes; ++j) {
    const int64_t pos = (pos0 + static_cast<int64_t>(m) * j / lanes) / r.lane_align * r.lane_align;
    const int row = static_cast<int>(pos - pos0);
    if (row - cuts.back() >= r.owner_min_rows && m - row >= r.owner_min_rows) cuts.push_back(row);
  }
  cuts.push_back(m);
  return cuts;
}

// Lanes per MoE call (the MoE is cheaper per row the more rows a call has; one call spans this many lanes).
inline int pf_moe_lanes(const PfLaneRule &r, int cards, int lanes, int m, const PfExact &x) {
  if (lanes < 1) return lanes;
  if (cards == 2 && x.owner_tp2 != 0 && x.moe_calls == 1) return lanes;
  if (cards == 2 && x.owner_tp2 != 0 && x.moe_calls == 2) return (lanes + 1) / 2;
  return m < r.moe_two_call_rows ? lanes : (lanes + 1) / 2;
}

// XEN_PF_SHARED_OWN on a call without lanes: two cards, the MoE's split send (moe_rows with one part), and no
// diagnostic that reads every row's shared term (calibration).
inline bool pf_shared_own_rows(const PfExact &x, int cards, bool send, bool lanes, bool reads_shared) {
  return x.shared_own && cards == 2 && send && !lanes && !reads_shared;
}

// The QSA indexer's select by owner rows in a lane (pf_lane_attention): four cards, or two with the switch.
inline bool pf_sel_by_owner(const PfLaneRule &r, int cards, const PfExact &x) { return cards == r.max_cards || (cards == 2 && x.sel_owner_tp2); }

// Whether each lane needs the selection's flag lines (Model::pf_init, `PairSplit::sel`): four cards always, two only with
// the select by owner (pfx_sel_bufs_). The same rule for the peer layout and the host-staged one (XEN_P2P_MODE=host):
// the host-staged setup used to build them for four cards only, so on two cards `sel` stayed empty (rows_max 0) and the first
// prompt with XEN_PF_SEL_OWNER_TP2 threw "pair_split_share: rows / buffer sets" (issue #12).
inline bool pf_sel_lines_needed(int cards, bool sel_bufs) { return cards == 4 || (cards == 2 && sel_bufs); }

// XEN_PF_ROUTE_OWNER_TP2 in a call by owner (Model::pf_start): two cards, the call in lanes, W4A16 prompt
// experts (moe_a8 false), and the MoE not routed by owner already (routed_a8: the W4A8 blocks' own routing by owner,
// which shares the int8 rows; four cards, or 160 / 320 columns per card). Then each row's owner runs the router + top-k
// (moe_rows_route, a8 false) and shares the ids and weights with the bf16 row.
inline bool pf_route_owner_bf16(const PfExact &x, int cards, bool lanes, bool moe_a8, bool routed_a8, bool four_cards = true) {
  // four cards: rows by owner is the default path, and the bf16-activation experts (w8r1, or int4 with --prefill-moe
  // w4a16) route by owner as the W4A8 blocks do (unless the blocks already route, routed_a8); four_cards false
  // (XEN_PF_ROUTE_OWNER_TP2=0) switches that off; two cards need the switch.
  if (!lanes || moe_a8 || routed_a8) return false;
  if (cards == 4) return four_cards;
  return cards == 2 && x.route_owner && x.owner_tp2 != 0;
}
// XEN_PF_ROUTE_OWNER_TP2 on four cards: unset / empty / "1" = on, "0" = off, anything else refused (raw value, so an
// explicit "0" is told apart from unset).
template <class GetRaw>
bool pf_route_owner_four_parse(GetRaw get_raw) {
  const char *v = get_raw("XEN_PF_ROUTE_OWNER_TP2");
  if (v == nullptr || *v == '\0' || std::strcmp(v, "1") == 0) return true;
  if (std::strcmp(v, "0") == 0) return false;
  throw std::invalid_argument(std::string("qwen38 model: XEN_PF_ROUTE_OWNER_TP2=") + v +
                              ": use 0 or 1 (unset / empty = 1 on four cards, 0 on two cards)");
}

// ---- the DFlash 2 drafter's context pass over a prompt's rows, off the first token's path ----
//
// A prompt call ends with the drafter's context pass (DFlash::prefill_ctx: fc over the call's captured features, the
// two-card sum, the norm, the five K | V projections, the ring writes), queued after the head's pick and before
// anything reads the pick back, so the first token waited for it. XEN_PF_DFLASH_CTX=N, a bit mask, default 0 (as before):
//   1 (after)  The pass of a prompt's LAST call (next_after < 0: its head picks the first token) is kept, not queued:
//              pf_finish keeps its arguments and the model queues the very same pass (the same rows, borrowed buffers
//              and wire parity; the parity is taken at pf_finish as before) at the start of the next model call that
//              queues device work (a draft, the next prompt call, a step, a snapshot, a fresh sequence, ...;
//              Model::drafter_ctx_flush). Only the head reads (the pick, the logits, the logprob statistics) run before
//              it, and they read nothing the pass writes. So the first token is read a pass earlier, and the drafter's
//              ring holds the same bits before its first draft, as everything else that reads the ring or the borrowed
//              buffers finds them as before.
//   2 (ring)   A call of more rows than the drafter's ring (DFlash::ring_tokens(): the 2,048 window + two blocks, 2,176)
//              runs the pass on its last ring rows only. The rows before them write the ring entries (position % ring)
//              that rows later in the same pass write again, so no draft, snapshot or later pass reads them; the kept
//              rows' bits do not depend on the rows beside them in the call (pf_dense.hpp: a row's result does not
//              depend on the call around it, the oneDNN route only where it gives those bits; the pair sum, the norm
//              and df_prep are per row). Saves ~47 % of every 4,096-row chunk's pass.
//   3          both.
// Not for merged calls (pf_finish_merged: 64..128-row members, eager as before) nor calibration loads.
struct PfDfCtx {
  bool after = false;  // bit 1
  bool ring = false;   // bit 2
  bool any() const { return after || ring; }
  int mask() const { return (after ? 1 : 0) | (ring ? 2 : 0); }
  bool operator==(const PfDfCtx &) const = default;
};

// What the DFlash context switches did (Model::prefill_dfctx_stats): passes kept past their call's pick, of them queued
// by a later call (drafter_ctx_flush), passes run on the ring's rows only and the rows they did not run.
struct PfDfCtxStats {
  int64_t kept = 0, flushed = 0, ring_calls = 0, ring_rows_skipped = 0;
};

template <class Get>
PfDfCtx pf_dfctx_parse(Get get) {
  PfDfCtx x;
  const char *v = get("XEN_PF_DFLASH_CTX");
  if (v == nullptr) return x;
  char *end = nullptr;
  const long n = std::strtol(v, &end, 10);
  if (end == v || *end != '\0' || n < 0 || n > 3)
    throw std::invalid_argument(std::string("qwen38 model: XEN_PF_DFLASH_CTX=") + v + ": takes 0..3 (1 = the last call's pass after its pick, 2 = the ring's rows only, 3 = both)");
  x.after = (n & 1) != 0;
  x.ring = (n & 2) != 0;
  return x;
}

// What applies on a load: a DFlash drafter loaded, not a calibration load.
inline PfDfCtx pf_dfctx_effective(const PfDfCtx &want, bool dflash, bool calib) {
  if (!dflash || calib) return PfDfCtx{};
  return want;
}

// The rows of an m-row call the pass skips (its first ones): with `ring`, those a later row of the same pass writes again
// (m - ring rows when m > ring), else 0. The pass then runs rows [skip, m) at positions pos0 + skip ...
inline int pf_dfctx_skip(const PfDfCtx &x, int m, int ring) {
  if (!x.ring || ring < 1 || m <= ring) return 0;
  return m - ring;
}

// Whether a single-sequence call's pass is kept past its pick: `after`, and the call's head picks the prompt's next token
// (next_after < 0: the prompt's last call). Calls whose next token is the prompt's own run the pass at once (the next
// call's features overwrite the ones it reads).
inline bool pf_dfctx_keep(const PfDfCtx &x, int32_t next_after) { return x.after && next_after < 0; }

// Whether a merged / fused call's per-member passes are kept past its members' picks: `after` and every member finishes
// its prompt (all_last == true).
inline bool pf_dfctx_keep_merged(const PfDfCtx &x, bool all_last) { return x.after && all_last; }

// ---- TP4 prefill owner-lane cap (XEN_PF_LANES_MAX=0..4) ----
//
// In TP4 prefill (pf_lane_count), chunks of >= 128 rows split by owner into 1 (< 640 rows), 2 (< 2048 rows), or 4
// lanes (>= 2048 rows). Under host-staged inter-card copies (XEN_P2P_MODE=host), fewer lanes mean fewer per-layer
// host barriers and larger contiguous transfers, with the exact same bits (lanes only cut at multiples of kPfLaneAlign).
// XEN_PF_LANES_MAX=N (0 or empty = default; 1..4 = cap lane count at N).
template <class Get>
int pf_lanes_max_parse(Get get) {
  const char *v = get("XEN_PF_LANES_MAX");
  if (v == nullptr) return 0;
  char *end = nullptr;
  const long n = std::strtol(v, &end, 10);
  if (end == v || *end != '\0' || n < 0 || n > 4)
    throw std::invalid_argument(std::string("qwen38 model: XEN_PF_LANES_MAX=") + v + ": takes 0..4 (0 or empty = default)");
  return static_cast<int>(n);
}

inline int pf_tp4_lane_count(int m, int lanes_max, int owner_min = 128, int two_lane = 640, int four_lane = 2048, int k_max = 4) {
  if (m < owner_min) return 0;
  const int base = m < two_lane ? 1 : m < four_lane ? 2 : k_max;
  return lanes_max > 0 && lanes_max < base ? lanes_max : base;
}

// ---- TP4 prefill MoE call split (XEN_PF_MOE_TWO_CALL_ROWS=1..65536; 0 / empty = the default kPfMoeTwoCallRows 2560) ----
// The MoE runs as one call over every lane while the call (the lanes' rows) is under this many rows, else two calls
// (pf_moe_lanes); a value above the chunk keeps it one call, 1 forces two. Bit-identical (a row's MoE bits do not
// depend on the call).
template <class Get>
int pf_moe_two_call_rows_parse(Get get) {
  const char *v = get("XEN_PF_MOE_TWO_CALL_ROWS");
  if (v == nullptr) return 0;
  char *end = nullptr;
  const long n = std::strtol(v, &end, 10);
  if (end == v || *end != '\0' || n < 1 || n > 65536)
    throw std::invalid_argument(std::string("qwen38 model: XEN_PF_MOE_TWO_CALL_ROWS=") + v +
                                ": takes 1..65536 (empty / 0 = the default 2560; above a chunk's rows = one MoE call)");
  return static_cast<int>(n);
}

}  // namespace xenithium::arch::qwen38
