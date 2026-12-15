// Xenithium · W8A8 (s8 x s8 DPAS) helpers for the int8-row experts (MoeWFmt::w8r1) prefill prototype.
// The W8 blob (pack.hpp moe_w8_layout) stores each (128-k group, 16-column tile) as 2,048 bytes in pack_dense_i8's
// order: 8 calls x 256 bytes (16 k x 16 columns in bf16-VNNI order: for call j, byte p*32 + lane*2 + e holds
// k = 16 j + 2 p + e). An s8 x s8 DPAS (tile/dpas_int8.hpp) needs 32-k x 16-column B operands of 512 bytes in int8
// VNNI order (dword (k/4)*16 + lane holds k%4..). One s8 call takes two consecutive stored 16-k calls (512 bytes) and
// is a 16-bit interleave: output word (q*32 + lane*2 + w) = stored word (h*128 + (2 ql + w)*16 + lane), h = q / 4,
// ql = q % 4, q = 0..7 (k/4), w = 0..1 (the word's k pair). Pure register permutation, no widening: the codes stay
// int8.
#pragma once

#include <sycl/ext/intel/esimd.hpp>

namespace xenithium::kernels::w8a8 {

namespace esimd = sycl::ext::intel::esimd;

inline constexpr int kOp8 = 512;  // bytes: the s8 x s8 B operand (32 k x 16 columns)

// One s8 x s8 DPAS B operand (512 bytes) from two stored W8 16-k calls (512 bytes = 256 uint16 words).
inline esimd::simd<int8_t, kOp8> to_s8_call(esimd::simd<uint16_t, kOp8 / 2> raw) SYCL_ESIMD_FUNCTION {
  esimd::simd<uint16_t, kOp8 / 2> out;
#pragma unroll
  for (int h = 0; h < 2; ++h)
#pragma unroll
    for (int ql = 0; ql < 4; ++ql)
#pragma unroll
      for (int w = 0; w < 2; ++w) {
        const int q = 4 * h + ql;
        out.template select<16, 2>(q * 32 + w) = raw.template select<16, 1>(h * 128 + (2 * ql + w) * 16);
      }
  return out.template bit_cast_view<int8_t>();
}

}  // namespace xenithium::kernels::w8a8
