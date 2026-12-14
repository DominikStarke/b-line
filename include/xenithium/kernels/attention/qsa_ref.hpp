// Xenithium · QSA constants, rotary table and the host reference (host-only: no SYCL). The
// semantics are in qsa.hpp. Built with precise floating point (xenithium_pack): the rotary table
// and the 8-bit KV codes must round like IEEE.
// Changed in 2026 by nxtlvltech for an unofficial Qwen4-35B-A3B / Arc Pro B70 port (not upstream; see NOTICE, CHANGES.md).
#pragma once

#include <cstddef>
#include <cstdint>
#include <vector>

namespace xenithium::kernels {

inline constexpr int kQsaRows = 4;          // rows per step
inline constexpr int kQsaDim = 256;         // head_dim (kernel constant)
inline constexpr int kQsaRot = 64;          // rotated dims (NeoX: pairs d, d + 32)
inline constexpr int kQsaIdxDim = 128;      // indexer head_dim
inline constexpr int kQsaIdxHeads = 4;      // indexer query heads (one key head)
inline constexpr int kQsaCompress = 4;      // tokens per compressed key block
inline constexpr int kQsaTopBlocks = 512;   // indexer_budget / compress
inline constexpr int kQsaMaxSel = kQsaTopBlocks * kQsaCompress + kQsaCompress - 1;  // 2,051 tokens
inline constexpr int kQsaPage = 64;         // tokens per KV page
inline constexpr int kQsaPageBlocks = kQsaPage / kQsaCompress;  // 16 compressed keys per page
inline constexpr int kQsaRing = 16;         // raw index keys kept per sequence (by position % 16)
inline constexpr int kQsaChunk = 16384;     // most blocks per select work-group
// The decode select (qsa_select) takes a row in one work-group up to this many blocks, deeper rows in chunks of
// kQsaChunk + a merge launch: on recorded decode rows one work-group selects 33K blocks in ~21 us and 66K in ~40, the
// chunked form ~30 at any depth past 32K (the merge launch costs ~13 us whatever it merges).
inline constexpr int kQsaSelWholeMax = 49152;
inline constexpr int kQsaPfTiles = 8;  // attention tiles per prefill work-group (online softmax)
inline constexpr int kQsaMinChunk = 4096;   // fewest blocks per chunk a caller may ask qsa_select for
inline constexpr int kQsaMaxChunks = 16;    // chunk work-groups per row (candidate lists of the merge)
inline constexpr int kQsaMaxBlocks = 262144;               // 1,048,576 tokens
inline constexpr int kQsaMaxTokens = kQsaMaxBlocks * kQsaCompress;
inline constexpr int kQsaTile = 64;         // attention tokens per work-group
inline constexpr int kQsaV4Group = 32;  // int8-v4: V dims per scale
inline constexpr int kQsaV4Scales = kQsaDim / kQsaV4Group;  // bf16 V scales per (token, kv head)
inline constexpr int kQsaTiles = (kQsaMaxSel + kQsaTile - 1) / kQsaTile;  // 33
// Partial slots per (row, kv head) at a tiling of tpw tiles per work-group (one partial per tile group): 33 for the
// decode's tiling, 5 for the prefill's 8 tiles. The attention instances and the merge index the partials with it.
inline constexpr int qsa_part_slots(int tpw) { return (kQsaTiles + tpw - 1) / tpw; }
// The KV split by tokens (qsa.hpp): a card attends to its half of a row's selection, two tokens of each block and up to
// two of the open block; the prefill walks all of that half's tiles in one work-group per row.
inline constexpr int kQsaSplitSel = (kQsaTopBlocks + 1) * (kQsaCompress / 2);                  // 1,026 tokens
inline constexpr int kQsaSplitPfTiles = (kQsaSplitSel + kQsaTile - 1) / kQsaTile;  // 17

// ---- rotary table (host) ------------------------------------------------------------------------
// bf16 [positions][64]: cos of the 32 frequencies | sin of them, times the attention factor.
// Static YaRN (factor > 1): inverse frequencies blend the original (pairs below `low`) and
// original / factor (above `high`) over a linear ramp; attention factor 1 + 0.1 ln(factor) unless
// given. Angles are fp32(p) * fp32(inv_freq) rounded to fp32.
struct QsaYarn {
  double factor = 1.0;      // 1 = no scaling
  int64_t orig = 262144;    // trained positions
  double beta_fast = 32, beta_slow = 1;
  double attn_factor = 0;   // 0 = 1 + 0.1 ln(factor)
};
struct QsaYarnBounds {
  int low = 0, high = 0;
};
QsaYarnBounds qsa_yarn_bounds(int rot_dim, double theta, int64_t orig, double beta_fast, double beta_slow);
// The static YaRN a load applies for a served context (XEN_CONTEXT, the longest request): factor 1 (the plain table) up
// to the trained positions, past them the smallest factor in steps of 0.01 with trained x factor >= context
// (333,000 of 262,144 -> 1.28; 524,288 -> 2; 1,048,576 -> 4). A smaller factor moves short contexts less.
QsaYarn qsa_yarn_for(int64_t context, int64_t trained);
std::vector<uint16_t> qsa_rope_table(int64_t positions, int rot_dim, double theta, const QsaYarn &y);
inline constexpr int kQsaRopeRow = kQsaRot;  // bf16 per position
// The rope row the prep kernel takes (host and kernel share this): `row` >= 0 and rows set: rows[row]; else the table row pos + rdelta.
template <class T>
constexpr const T *qsa_prep_rope_row(const T *table, int rdelta, const T *rows, int row, int pos) {
  return rows && row >= 0 ? rows + static_cast<size_t>(row) * kQsaRopeRow : table + static_cast<size_t>(pos + rdelta) * kQsaRopeRow;
}
// The call row whose rope row a compressed key of block b takes (the block's first token), -1 when that token is before the
// call (pos0 = the segment's first position, rbase = its first row): the table row b x 4 + rdelta then.
constexpr int qsa_key_rope_row(int b, int pos0, int rbase) { return b * kQsaCompress >= pos0 ? rbase + b * kQsaCompress - pos0 : -1; }


// ---- host reference ----------------------------------------------------------------------------
// gemma RMSNorm then NeoX rope over the first 64 dims, on bf16 values; out bf16 values.
void qsa_ref_norm_rope(const float *x, const float *w, int dim, const uint16_t *rope_row, float eps, float *out);
// int8 (qsa.hpp): *scale = amax / 127, codes = rne(x (127 / amax)) clamped to +-127; all zero: 0, 0.
void qsa_ref_i8(const float *x, int n, int8_t *codes, float *scale);
// int8-v4's V row (qsa.hpp), 256 values: per group of kQsaV4Group dims a bf16 scale s = bf16(amax / 7) (bits in scales[g]),
// codes = rne(x (1 / s)) clamped to +-7 (both divisions IEEE); an all-zero group: s = 0, codes 0.
void qsa_ref_v4(const float *x, int8_t *codes, uint16_t *scales);
// ---- QAT NVFP4 K / V (qwen4_moe: the model was trained with this fake-quant on post-norm, post-RoPE K and V; vLLM
// qsa_nvfp4.py _store_qat_row, SGLang applies the same round-trip to a BF16 cache) ----
// Per 16 values: scale = e4m3(clamp(amax x (1 / 6), 2^-9, 448)) (RNE; a non-finite amax: the NaN byte 0x7F, codes against 448), code =
// how many of the thresholds {0.25, 0.75, 1.25, 1.75, 2.5, 3.5, 5} x scale |x| passes (> at 0.25 / 1.25 / 2.5 / 5, >= at
// 0.75 / 1.75 / 3.5: round to the nearest E2M1 magnitude {0, .5, 1, 1.5, 2, 3, 4, 6}, ties to the even code), sign in
// bit 3; two codes per byte (the even value in the low nibble), then the n / 16 scale bytes.
inline constexpr int kQsaFp4Group = 16;
uint8_t qsa_e4m3_bits(float v);   // RNE, v in [2^-9, 448] (subnormals below 2^-6), the IEEE fp32 of the code exact
float qsa_e4m3_value(uint8_t b);  // 0x7F / 0xFF: NaN
// x [n] (n % 16 == 0) -> codes [n / 2] (packed) + scales [n / 16]
void qsa_ref_nvfp4(const float *x, int n, uint8_t *codes, uint8_t *scales);
// the dequantised values: sign x {0, .5, 1, 1.5, 2, 3, 4, 6}[code] x scale (exact in bf16: <= 7 significant bits)
void qsa_ref_nvfp4_dequant(const uint8_t *codes, const uint8_t *scales, int n, float *out);
// x -> its QAT value (quantise then dequantise), in place allowed
void qsa_ref_fp4_roundtrip(const float *x, int n, float *out);

// Compressed key of a block from its 4 raw keys (bf16 values [4][128]), rope row of its first token.
void qsa_ref_compress(const float *raw4, const float *w, const uint16_t *rope_row, float eps, float *kc);
// Block score: sum_h relu(iq_h . kc) / sqrt(128); iq [4][128].
double qsa_ref_score(const float *iq, const float *kc);
// Top-k keys (ties: lowest index), ascending ids; all of them when n <= k.
std::vector<int> qsa_ref_select(const uint32_t *keys, int n, int k);
// Token list of a row at position p from its selected blocks (nblk = (p + 1) / 4).
std::vector<int> qsa_ref_tokens(const std::vector<int> &blocks, int p);
// softmax(q . K / 16) . V for one q head over ntok tokens; K / V values [ntok][256]; o [256].
void qsa_ref_attend(const float *q, int ntok, const float *K, const float *V, double *o);
// gated output of one head: bf16(bf16(o) bf16(sigmoid(gate))).
void qsa_ref_gate(const double *o, const float *gate, float *out);

// Which head shapes the attention kernel is built for (qsa.hpp's QsaShape / qsa_heads_built; here on plain ints so a
// host gate can check it without the SYCL headers): q_heads / kv_heads over `cards` cards, card `card`, split_tokens =
// QsaShape::split == tokens. qwen4_exp: 12 q heads per kv head (12 or 6 per card, or 12 with the split by tokens);
// qwen4_moe: 8 (8 per card on 1 or 2 cards; on 4 cards 4 per card, the kv head whole on two cards by the heads split or
// its tokens split, where the attention runs the group's 8). Anything else is refused.
inline bool qsa_heads_built_for(int q_heads, int kv_heads, int cards, int card, bool split_tokens) {
  if (cards < 1 || card < 0 || card >= cards || kv_heads <= 0 || q_heads % kv_heads || q_heads % cards) return false;
  const int grp = q_heads / kv_heads, hq = q_heads / cards;
  const int hkv = kv_heads >= cards ? kv_heads / cards : 1;
  const int lgrp = hq / hkv;
  const int ways = split_tokens && kv_heads < cards ? cards / kv_heads : 1;
  if (ways > 2) return false;
  if (kv_heads % cards != 0 && !(cards % kv_heads == 0 && grp % (cards / kv_heads) == 0)) return false;
  if (grp == 12) return lgrp == 12 || lgrp == 6;
  if (grp == 8) return lgrp == 8 || lgrp == 4;
  return false;
}

}  // namespace xenithium::kernels
