// Xenithium · qwen38 serving-option policy (serve.cpp): the step-row default and the expert-form checks against the
// checkpoint's expert format. Host-visible (inline, no device types) so the host gates can test them without the
// device libraries.
// Changed in 2026 by nxtlvltech for an unofficial Qwen4-35B-A3B / Arc Pro B70 port (not upstream; see NOTICE, CHANGES.md).
#pragma once

#include <string>
#include <string_view>

#include "xenithium/arch/qwen38/arch.hpp"
#include "xenithium/kernels/rows.hpp"
#include "xenithium/serve/backend.hpp"
#include "xenithium/serve/options.hpp"
#include "xenithium/util/env.hpp"

namespace xenithium::arch::qwen38 {

// The rows a decode step may carry when --step-rows is 0 (the model's default). Four cards keep the 64-row shape by
// default for int4 experts: the budget follows the stream count (StepModelAdapter::step_rows_at: 16 rows below 6
// streams, 32 from 6, 64 from 9), so few streams keep their narrow steps. 128-row steps are opt-in via --step-rows 128 /
// XEN_STEP_ROWS=128 (four cards only; 16+ streams use 128 rows so speculative decoding stays active at 64 users and hits
// depth-7 at 16). One and two cards keep 16 (their wider steps are opt-in up to 32). int8-row experts (w8r1) run the
// same rows on four cards (their 4-128-row shapes: the W8 wide decode runs 64- and 128-row steps like int4); on one or
// two cards they keep 4-32 rows (the wide shapes need the four-card expert TP).
inline constexpr int kDefaultStepRows = kernels::kStepRows16, kDefaultStepRowsTp4 = kernels::kStepRows64;
inline int q38_step_rows(const serve::Options &o, ExpertFormat wfmt) {
  (void)wfmt;
  const int dflt = o.tp == 4 ? kDefaultStepRowsTp4 : kDefaultStepRows;
  return o.step_rows_or(dflt);
}

// The prefill experts' form when --prefill-moe is auto. Four cards take W4A8: their block kernels read int8 x and h on
// s8 x s4 DPAS (prompt read +3.1..3.4 % over w4a16 at 32K-128K, KL to the reference 0.038 against w4a16's 0.047). Two
// cards keep w4a16: their W4A8 blocks read the prompt at the same speed (the cold experts' reads set the pace there) and
// change the numerics. One card's W4A8 is the older per-segment form, slower than the W4A16 blocks.
// int8-row experts (Config::wfmt w8r1) run W8A16: auto, w8a16 and w4a16 (bf16 activations) all name it. --prefill-moe w8a8
// is the opt-in gate_up-only W8A8 prototype on four cards (int8 prompt activations, s8 x s8 DPAS; down stays W8A16,
// not bit-identical to W8A16).
inline std::string_view prefill_moe_of(const serve::Options &o, const Config &c) {
  if (c.wfmt == ExpertFormat::w8r1) return o.prefill_moe == "w8a8" ? "w8a8" : "w8a16";
  if (o.prefill_moe != "auto") return o.prefill_moe;
  return o.tp == 4 ? "w4a8" : "w4a16";
}

// The expert-form flags against the checkpoint's expert format: int8 rows (w8r1) run W8A16 only, on two or four cards
// (one card holds 30.1 GiB of int8 experts in its 31.3 GiB: refused unless XEN_W8_ONE_CARD=1, which leaves most of them
// in host RAM, read over PCIe every step); w8a16 asks for int8 experts. --decode-moe w4a16 (the default) names bf16
// activations, so it stands for W8A16 on an int8 checkpoint. Four cards take 64- / 128-row steps like int4 (the W8 wide
// shapes); one or two cards have 4-32-row shapes only and a wider --step-rows is refused.
inline void check_expert_forms(const serve::Options &o, const Config &c) {
  if (c.wfmt != ExpertFormat::w8r1) {
    if (o.decode_moe == "w8a16" || o.prefill_moe == "w8a16")
      throw serve::OptionError("--decode-moe / --prefill-moe w8a16: this checkpoint's experts are int4 (w4g128); w8a16 needs the int8 bake (xenithium-bake rtn --bits 8, scripts/b70/bake.sh BITS=8)");
    if (o.prefill_moe == "w8a8")
      throw serve::OptionError("--prefill-moe w8a8: this checkpoint's experts are int4 (w4g128); the W8A8 gate_up prototype needs the int8 bake (w8r1)");
    return;
  }
  if (o.decode_moe == "w4a8") throw serve::OptionError("--decode-moe w4a8: this checkpoint's experts are int8 rows (w8r1), which run W8A16 only (--decode-moe auto|w8a16|w4a16)");
  if (o.prefill_moe == "w4a8" || o.prefill_moe == "w4a16-fast")
    throw serve::OptionError("--prefill-moe " + o.prefill_moe + ": this checkpoint's experts are int8 rows (w8r1), which run W8A16 only (--prefill-moe auto|w8a16|w4a16|w8a8)");
  if (o.prefill_moe == "w8a8" && o.tp != 4)
    throw serve::OptionError("--prefill-moe w8a8: the W8A8 gate_up prototype is built for four cards (128 columns per card); --prefill-moe w8a16 on one or two");
  if (o.moe_cpu != "off") throw serve::OptionError("--moe-cpu " + o.moe_cpu + ": the CPU path reads int4 experts; with int8 experts (w8r1) every expert stays on the cards (--moe-cpu off)");
  if (o.tp != 4 && o.step_rows > kernels::kStepRows32)
    throw serve::OptionError("--step-rows " + std::to_string(o.step_rows) + ": int8 experts (w8r1) run steps above 32 rows on four cards only (the 64 / 128-row shapes need "
                             "the four-card expert TP)");
  if (o.tp == 1 && !util::env_flag("XEN_W8_ONE_CARD"))
    throw serve::OptionError("int8 experts (w8r1) need two 32 GB cards (--tp 2) or four (--tp 4): on one card the experts alone take 30.1 GiB of its 31.3 GiB, so most of them "
                             "would be read over PCIe every step. XEN_W8_ONE_CARD=1 tries it anyway (slow); the int4 bake fits one card");
}

}  // namespace xenithium::arch::qwen38
