// Xenithium · the hyper-connection fused kernels' build-time shapes (pure ints: host-testable, no SYCL).
// hc_fused.cpp: 4 residual streams; hidden 2560 (qwen38) or 2048 (qwen4_moe).
//   hc_pair_norm_shape_ok -> hc_pair_norm_supported (hc_pair_combine_norm: TP2 plain pair or TP4 quad wire)
//   hc_sum_norm_shape_ok  -> hc_sum_norm_supported (hc_sum_combine_norm: four-card owner sum, prefill)
#pragma once

namespace xenithium::kernels {

inline constexpr bool hc_pair_norm_shape_ok(int streams, int hidden) { return streams == 4 && (hidden == 2560 || hidden == 2048); }
inline constexpr bool hc_sum_norm_shape_ok(int streams, int hidden) { return streams == 4 && (hidden == 2560 || hidden == 2048); }

}  // namespace xenithium::kernels
