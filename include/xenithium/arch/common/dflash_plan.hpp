// Xenithium · host-side placement of a DFlash 2 / DSpine drafter's tensors (no SYCL).
// dflash_dense_plan is shared by the loader and the host tests: a bf16 `.weight` Linear keeps the
// existing path (int8 / bf16, or RTN int4 for q / o / gate | up / down at dense_bytes 4); a GPTQ
// int4 Linear (`.qweight` / `.scales` / `.qzeros`, sym, group 128, no act order: DFlashConfig::load checks the
// checkpoint's quantization_config) reuses the 27B body's layout (kept int4 where the drafter would RTN, otherwise
// dequantised to the dense precision).
#pragma once

#include <cstdint>
#include <vector>

#include "xenithium/model/arch.hpp"
#include "xenithium/model/checkpoint.hpp"

namespace xenithium::arch {

// The drafter's tensors split over `cards` cards: q heads, intermediate columns and the feature columns (target
// layers x hidden) divide over the cards; the kv heads divide too, or - fewer kv heads than cards (Qwen4's 2 on 4
// cards: kv-head replication) - cards / kv heads cards hold one kv head whole (dflash_plan's base_heads /
// append_heads), each with its share of that head's q heads; every card's q heads belong to its kv head. Each card's
// q heads per kv head (hq / hkv) must be whole and at most max_group (kernels::kDfMaxGroup, df_attn's SLM shape).
inline bool dflash_split_ok(int q_heads, int kv_heads, int inter, int cards, int64_t feature_cols, int max_group = 8) {
  if (cards < 1 || q_heads <= 0 || kv_heads <= 0 || q_heads % kv_heads || q_heads % cards || inter % cards || feature_cols % (cards * 128)) return false;
  if (kv_heads % cards != 0 && !(cards % kv_heads == 0)) return false;
  const int hq = q_heads / cards, hkv = kv_heads >= cards ? kv_heads / cards : 1;
  return hq % hkv == 0 && hq / hkv <= max_group;
}

// layers = DFlashConfig::layers; dspine = Kind::dspine (no convolution / selector).
// dense_bytes 1 = int8 per row, 2 = bf16, 4 = int4 by RTN (q, o, gate | up, down; the rest int8).
// kv_heads / cards: fewer kv heads than cards (Qwen4's 2 kv heads on 4 cards) replicate each kv head: cards 2h and
// 2h + 1 hold kv head h whole (base_heads / append_heads on k_proj / v_proj), each with its share of its q heads.
std::vector<model::DenseSpec> dflash_dense_plan(const model::Checkpoint &ck, int layers, int dense_bytes, bool dspine = false,
                                                int kv_heads = 0, int cards = 1);

}  // namespace xenithium::arch
