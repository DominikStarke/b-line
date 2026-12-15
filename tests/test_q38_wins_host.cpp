// Host-only gate for q38-wins (c282): verifies every pure-CPU contract added on branch q38-wins:
//   1. moe_wire_ref.hpp: TP2 & TP4 fp32/bf16 wire reference (exact pair-order sum, non-reassociation, commutativity, error bounds, empty-word guard).
//   2. decode_tuning.hpp: XEN_DEC_OWNER_MIN_ROWS (default 6, 12/16, bounds 4..129), XEN_DEC_SKIP_FINAL_RES_SHARE (suppressed with MTP),
//      XEN_DFLASH_WIRE_BF16 resolution, XEN_HC_PAIR_NORM row caps.
//   3. server_cli::parse (tools/server/options.cpp): --decode-wire / XEN_DECODE_WIRE, --decode-moe-wire / XEN_DECODE_MOE_WIRE,
//      --q38-drafter-int4 / XEN_Q38_DRAFTER_INT4 (defaults unchanged, CLI > env > default, bad values exit 2).
//   4. dflash_dense_plan: dense_bytes=1 keeps i8, dense_bytes=4 switches q/o/gate|up/down to w4r while keeping fc/kv/conv/selector i8.
//   5. scripts/start-server.sh (SERVE_DRY_RUN=1): defaults pass, valid new switches pass, bad values rejected with exit 1.
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <functional>
#include <map>
#include <random>
#include <stdexcept>
#include <string>
#include <sys/wait.h>
#include <unistd.h>
#include <vector>

#include "../tools/server/options.hpp"
#include "xenithium/arch/common/dflash_plan.hpp"
#include "xenithium/arch/qwen38/decode_tuning.hpp"
#include "xenithium/arch/qwen38/step_vram.hpp"
#include "xenithium/kernels/moe/moe_wire_ref.hpp"
#include "xenithium/kernels/residual/hc_shape.hpp"
#include "xenithium/model/checkpoint.hpp"
#include "xenithium/serve/options.hpp"

namespace fs = std::filesystem;
namespace k = xenithium::kernels;
namespace q38 = xenithium::arch::qwen38;
namespace m = xenithium::model;

namespace {

int g_checks = 0, g_failures = 0;

void expect(bool ok, const std::string &what) {
  ++g_checks;
  if (!ok) {
    ++g_failures;
    std::printf("[FAIL] %s\n", what.c_str());
  } else {
    std::printf("[PASS] %s\n", what.c_str());
  }
}

bool throws_invalid(const std::function<void()> &fn) {
  try {
    fn();
  } catch (const std::invalid_argument &) {
    return true;
  }
  return false;
}

uint16_t f2bf(float f) {
  uint32_t u;
  std::memcpy(&u, &f, 4);
  u += 0x7fffu + ((u >> 16) & 1u);
  return static_cast<uint16_t>(u >> 16);
}
float bf2f(uint16_t b) {
  const uint32_t u = static_cast<uint32_t>(b) << 16;
  float f;
  std::memcpy(&f, &u, 4);
  return f;
}

int parse_line(const std::vector<const char *> &args, xenithium::serve::Options &o) {
  std::vector<char *> argv;
  for (const char *a : args) argv.push_back(const_cast<char *>(a));
  return xenithium::server_cli::parse(static_cast<int>(argv.size()), argv.data(), o);
}

void clear_cli_env() {
  for (const char *name : {"XEN_DECODE_WIRE", "XEN_DECODE_MOE_WIRE", "XEN_Q38_DRAFTER_INT4", "XEN_DRAFTER_INT4"})
    unsetenv(name);
}

void write_safetensors(const fs::path &p, const std::vector<std::pair<std::string, std::vector<int64_t>>> &tensors) {
  std::string hdr = "{";
  uint64_t off = 0;
  for (size_t i = 0; i < tensors.size(); ++i) {
    if (i > 0) hdr += ",";
    uint64_t elems = 1;
    for (int64_t d : tensors[i].second) elems *= static_cast<uint64_t>(d);
    const uint64_t bytes = elems * 2;  // BF16
    hdr += "\"" + tensors[i].first + "\":{\"dtype\":\"BF16\",\"shape\":[";
    for (size_t j = 0; j < tensors[i].second.size(); ++j) {
      if (j > 0) hdr += ",";
      hdr += std::to_string(tensors[i].second[j]);
    }
    hdr += "],\"data_offsets\":[" + std::to_string(off) + "," + std::to_string(off + bytes) + "]}";
    off += bytes;
  }
  hdr += "}";
  std::ofstream o(p, std::ios::binary);
  const uint64_t n = hdr.size();
  for (int i = 0; i < 8; ++i) o.put(static_cast<char>((n >> (8 * i)) & 0xff));
  o << hdr;
  const std::string zeros(static_cast<size_t>(off), '\0');
  o.write(zeros.data(), static_cast<std::streamsize>(zeros.size()));
}

int run_start_server_dry(const std::string &script, const std::vector<std::pair<std::string, std::string>> &env_kv) {
  const pid_t pid = ::fork();
  if (pid < 0) return -1;
  if (pid == 0) {
    // Clean environment for deterministic validation
    for (const char *kname : {"XEN_DECODE_WIRE", "XEN_DECODE_MOE_WIRE", "XEN_MOE_WIRE_BF16", "XEN_DFLASH_WIRE_BF16",
                              "XEN_DEC_OWNER_MIN_ROWS", "XEN_DEC_SKIP_FINAL_RES_SHARE", "XEN_Q38_DRAFTER_INT4",
                              "XEN_HC_PAIR_NORM", "XEN_P2P_MODE", "XEN_MODEL_ENV"})
      unsetenv(kname);
    setenv("SERVE_DRY_RUN", "1", 1);
    setenv("XEN_MODEL_ENV", "/nonexistent-q38-wins-test.env", 1);
    for (const auto &[kname, kval] : env_kv) setenv(kname.c_str(), kval.c_str(), 1);
    FILE *devnull = std::fopen("/dev/null", "w");
    if (devnull) {
      ::dup2(::fileno(devnull), STDOUT_FILENO);
      ::dup2(::fileno(devnull), STDERR_FILENO);
      std::fclose(devnull);
    }
    ::execlp("bash", "bash", script.c_str(), static_cast<char *>(nullptr));
    ::_exit(127);
  }
  int status = 0;
  if (::waitpid(pid, &status, 0) < 0) return -1;
  return WIFEXITED(status) ? WEXITSTATUS(status) : -1;
}

void test_moe_wire_ref() {
  std::mt19937 rng(282u);
  std::normal_distribution<float> nd(0.f, 2.f);
  bool pair_ok = true, quad_ok = true, quad_comm = true, quad_bound = true;
  double n32 = 0, n16 = 0, den = 0;
  for (int i = 0; i < 4096; ++i) {
    const float p0 = nd(rng), p1 = nd(rng), p2 = nd(rng), p3 = nd(rng);
    // TP2
    const uint16_t s2_32 = k::moe_pair_sum16(p0, p1, false), s2_16 = k::moe_pair_sum16(p0, p1, true);
    pair_ok &= s2_32 == k::moe_pair_sum16(p1, p0, false) && s2_16 == k::moe_pair_sum16(p1, p0, true);
    pair_ok &= s2_32 == f2bf(p0 + p1) && s2_16 == f2bf(bf2f(f2bf(p0)) + bf2f(f2bf(p1)));
    // TP4: exact pair order ((p0 + p1) + (p2 + p3))
    const uint16_t s4_32 = k::moe_quad_sum16(p0, p1, p2, p3, false);
    const uint16_t s4_16 = k::moe_quad_sum16(p0, p1, p2, p3, true);
    volatile float lo32 = p0 + p1, hi32 = p2 + p3, sum32 = lo32 + hi32;
    volatile float lo16 = bf2f(f2bf(p0)) + bf2f(f2bf(p1)), hi16 = bf2f(f2bf(p2)) + bf2f(f2bf(p3)), sum16 = lo16 + hi16;
    quad_ok &= s4_32 == f2bf(static_cast<float>(sum32)) && s4_16 == f2bf(static_cast<float>(sum16));
    // Commutativity within each pair and swapping the two pairs
    quad_comm &= s4_32 == k::moe_quad_sum16(p1, p0, p2, p3, false) && s4_32 == k::moe_quad_sum16(p0, p1, p3, p2, false) &&
                 s4_32 == k::moe_quad_sum16(p2, p3, p0, p1, false);
    quad_comm &= s4_16 == k::moe_quad_sum16(p1, p0, p2, p3, true) && s4_16 == k::moe_quad_sum16(p0, p1, p3, p2, true) &&
                 s4_16 == k::moe_quad_sum16(p2, p3, p0, p1, true);
    // Error bound vs exact fp64 sum
    const double ex = static_cast<double>(p0) + p1 + p2 + p3;
    const double d32 = bf2f(s4_32) - ex, d16 = bf2f(s4_16) - ex;
    const double abs_sum = std::fabs(p0) + std::fabs(p1) + std::fabs(p2) + std::fabs(p3);
    const double lim = 1.02 * (std::ldexp(abs_sum, -8) + std::ldexp(std::max(std::fabs(ex), std::fabs(static_cast<double>(bf2f(s4_16)))), -8)) + 1e-30;
    quad_bound &= std::fabs(d16) <= lim;
    n32 += d32 * d32, n16 += d16 * d16, den += ex * ex;
  }
  // Non-reassociation proof: (1e6 + -1e6) + (0.25 + 0.25) = 0.5, whereas ((1e6 + 0.25) + -1e6) + 0.25 = 0.25
  const uint16_t non_reassoc_32 = k::moe_quad_sum16(1e6f, -1e6f, 0.25f, 0.25f, false);
  const uint16_t non_reassoc_16 = k::moe_quad_sum16(1048576.f, -1048576.f, 0.25f, 0.25f, true);
  expect(pair_ok, "moe_wire_ref: TP2 pair_sum16 fp32 & bf16 rules + commutativity");
  expect(quad_ok && quad_comm, "moe_wire_ref: TP4 quad_sum16 fp32 & bf16 rules + pair/cross-pair commutativity");
  expect(bf2f(non_reassoc_32) == 0.5f && bf2f(non_reassoc_16) == 0.5f,
         "moe_wire_ref: TP4 quad_sum16 preserves non-reassociated (p0+p1)+(p2+p3) order");
  const double e32 = std::sqrt(n32 / den), e16 = std::sqrt(n16 / den);
  expect(quad_bound && e16 < 1.0 / 128 && e16 <= 4.0 * e32,
         "moe_wire_ref: TP4 bf16 error bound + rel L2 (" + std::to_string(e16) + " vs fp32 " + std::to_string(e32) + ")");
  expect(k::moe_wire16_word(0xffffu, 0xffffu) == k::kMoeWire16NanWord && k::moe_wire16_word(0x3f80u, 0xbf80u) == 0xbf803f80u,
         "moe_wire_ref: moe_wire16_word guards 0xFFFFFFFF empty sentinel");
}

void test_decode_tuning() {
  expect(q38::kDefaultDecOwnerMinRows == 6 && q38::kMinDecOwnerMinRows == 4 && q38::kMaxDecOwnerMinRows == 129,
         "decode_tuning: default/min/max owner row constants (6 / 4 / 129)");
  expect(q38::parse_dec_owner_min_rows(nullptr) == 6 && q38::parse_dec_owner_min_rows("") == 6 &&
             q38::parse_dec_owner_min_rows("4") == 4 && q38::parse_dec_owner_min_rows("6") == 6 &&
             q38::parse_dec_owner_min_rows("12") == 12 && q38::parse_dec_owner_min_rows("16") == 16 &&
             q38::parse_dec_owner_min_rows("129") == 129,
         "decode_tuning: parse_dec_owner_min_rows accepts default, 12, 16, and edges 4..129");
  bool bad_min_rejected = true;
  for (const char *bad : {"0", "3", "130", "-1", " 12", "+12", "12x", "abc"})
    bad_min_rejected &= throws_invalid([&] { (void)q38::parse_dec_owner_min_rows(bad); });
  expect(bad_min_rejected, "decode_tuning: parse_dec_owner_min_rows rejects out-of-range and non-integer strings");

  // dec_by_owner_for across TP1/TP2/TP4 and thresholds 6, 12, 16, 129
  bool owner_ok = true;
  for (int r = 1; r <= 128; ++r) {
    owner_ok &= !q38::dec_by_owner_for(1, r, 4) && !q38::dec_by_owner_for(2, r, 4);
    owner_ok &= q38::dec_by_owner_for(4, r, 6) == (r >= 6);
    owner_ok &= q38::dec_by_owner_for(4, r, 12) == (r >= 12);
    owner_ok &= q38::dec_by_owner_for(4, r, 16) == (r >= 16);
    owner_ok &= !q38::dec_by_owner_for(4, r, 129);
  }
  expect(owner_ok, "decode_tuning: dec_by_owner_for matches TP4 cliff fixes (6, 12, 16, 129) and stays off on TP1/TP2");

  // parse_dec_flag & should_skip_final_res_share
  expect(!q38::parse_dec_flag("F", nullptr) && !q38::parse_dec_flag("F", "") && !q38::parse_dec_flag("F", "0") &&
             q38::parse_dec_flag("F", "1"),
         "decode_tuning: parse_dec_flag handles empty/0/1");
  bool bad_flag_rejected = true;
  for (const char *bad : {"2", "-1", "true", "on", "yes"})
    bad_flag_rejected &= throws_invalid([&] { (void)q38::parse_dec_flag("F", bad); });
  expect(bad_flag_rejected, "decode_tuning: parse_dec_flag rejects non-0/1 values");
  expect(!q38::should_skip_final_res_share(false, false) && !q38::should_skip_final_res_share(false, true) &&
             q38::should_skip_final_res_share(true, false) && !q38::should_skip_final_res_share(true, true),
         "decode_tuning: should_skip_final_res_share active only when requested and MTP is absent");

  // resolve_dflash_wire_bf16
  expect(!q38::resolve_dflash_wire_bf16(false, nullptr) && q38::resolve_dflash_wire_bf16(true, nullptr) &&
             !q38::resolve_dflash_wire_bf16(false, "") && q38::resolve_dflash_wire_bf16(true, "") &&
             !q38::resolve_dflash_wire_bf16(true, "0") && q38::resolve_dflash_wire_bf16(false, "1") &&
             throws_invalid([] { (void)q38::resolve_dflash_wire_bf16(false, "bf16"); }),
         "decode_tuning: resolve_dflash_wire_bf16 follows --decode-wire, allows 0/1 override, rejects invalid");

  expect(q38::hc_pair_norm_max_rows(4) == 16 && q38::hc_pair_norm_max_rows(2) == 32,
         "decode_tuning: hc_pair_norm_max_rows returns 16 (TP4) and 32 (TP2)");
  // the fused pair / quad norm and the four-card owner sum take 4 streams of hidden 2560 or 2048 only
  expect(k::hc_pair_norm_shape_ok(4, 2560) && k::hc_pair_norm_shape_ok(4, 2048) && k::hc_sum_norm_shape_ok(4, 2560) && k::hc_sum_norm_shape_ok(4, 2048) &&
             !k::hc_pair_norm_shape_ok(4, 4096) && !k::hc_pair_norm_shape_ok(3, 2048) && !k::hc_sum_norm_shape_ok(4, 5120) && !k::hc_sum_norm_shape_ok(2, 2048),
         "hc_shape: hc_pair_norm / hc_sum_norm take 4 streams of hidden 2560 or 2048 (qwen38 / qwen4_moe), nothing else");
}

void test_cli_options() {
  clear_cli_env();
  {
    xenithium::serve::Options o;
    expect(parse_line({"xenithium-server", "--model", "/tmp"}, o) == -1 && o.decode_wire == "auto" &&
               o.decode_moe_wire == "auto" && o.q38_drafter_int4 == 0 && o.drafter_int4 == 1,
           "cli: defaults unchanged (decode_wire=auto, decode_moe_wire=auto, q38_drafter_int4=0, drafter_int4=1)");
  }
  setenv("XEN_DECODE_WIRE", "bf16", 1);
  setenv("XEN_DECODE_MOE_WIRE", "bf16", 1);
  setenv("XEN_Q38_DRAFTER_INT4", "1", 1);
  {
    xenithium::serve::Options o;
    expect(parse_line({"xenithium-server", "--model", "/tmp"}, o) == -1 && o.decode_wire == "bf16" &&
               o.decode_moe_wire == "bf16" && o.q38_drafter_int4 == 1,
           "cli: env fallbacks activate decode_wire, decode_moe_wire, q38_drafter_int4");
  }
  {
    xenithium::serve::Options o;
    expect(parse_line({"xenithium-server", "--model", "/tmp", "--decode-wire", "fp32", "--decode-moe-wire", "auto",
                       "--q38-drafter-int4", "0"},
                      o) == -1 &&
               o.decode_wire == "fp32" && o.decode_moe_wire == "auto" && o.q38_drafter_int4 == 0,
           "cli: explicit CLI flags beat env variables");
  }
  clear_cli_env();
  {
    xenithium::serve::Options o;
    expect(parse_line({"xenithium-server", "--model", "/tmp", "--decode-wire", "int8"}, o) == 2 &&
               parse_line({"xenithium-server", "--model", "/tmp", "--decode-moe-wire", "int4"}, o) == 2 &&
               parse_line({"xenithium-server", "--model", "/tmp", "--q38-drafter-int4", "2"}, o) == 2,
           "cli: invalid CLI values exit 2");
  }
  bool bad_env = true;
  for (const auto &[kname, val] : std::vector<std::pair<const char *, const char *>>{
           {"XEN_DECODE_WIRE", "bogus"}, {"XEN_DECODE_MOE_WIRE", "yes"}, {"XEN_Q38_DRAFTER_INT4", "true"}}) {
    clear_cli_env();
    setenv(kname, val, 1);
    xenithium::serve::Options o;
    bad_env &= parse_line({"xenithium-server", "--model", "/tmp"}, o) == 2;
  }
  clear_cli_env();
  expect(bad_env, "cli: invalid env values exit 2");
}

void test_dflash_int4_plan() {
  const char *tmp = std::getenv("TMPDIR");
  const fs::path dir = fs::path(tmp ? tmp : "/tmp") / ("xen-q38-wins-dflash-" + std::to_string(::getpid()));
  fs::remove_all(dir);
  fs::create_directories(dir);
  constexpr int kLayers = 5;
  std::vector<std::pair<std::string, std::vector<int64_t>>> ts = {
      {"fc.weight", {16, 16}},
      {"hidden_norm.weight", {16}},
      {"norm.weight", {16}},
      {"candidate_selector.hidden_projection.weight", {16, 16}},
  };
  for (int l = 0; l < kLayers; ++l) {
    const std::string L = "layers." + std::to_string(l) + ".";
    ts.push_back({L + "input_layernorm.weight", {16}});
    ts.push_back({L + "post_attention_layernorm.weight", {16}});
    ts.push_back({L + "self_attn.q_proj.weight", {16, 16}});
    ts.push_back({L + "self_attn.k_proj.weight", {16, 16}});
    ts.push_back({L + "self_attn.v_proj.weight", {16, 16}});
    ts.push_back({L + "self_attn.o_proj.weight", {16, 16}});
    ts.push_back({L + "self_attn.q_norm.weight", {16}});
    ts.push_back({L + "self_attn.k_norm.weight", {16}});
    ts.push_back({L + "mlp.gate_proj.weight", {16, 16}});
    ts.push_back({L + "mlp.up_proj.weight", {16, 16}});
    ts.push_back({L + "mlp.down_proj.weight", {16, 16}});
    ts.push_back({L + "attention_conv.kernel_projection.weight", {16, 16}});
    ts.push_back({L + "attention_conv.base_kernel", {16}});
    ts.push_back({L + "mlp_conv.kernel_projection.weight", {16, 16}});
    ts.push_back({L + "mlp_conv.base_kernel", {16}});
  }
  write_safetensors(dir / "model.safetensors", ts);
  const auto ck = m::Checkpoint::open(dir.string());
  using Store = m::DenseSpec::Store;
  const auto p1 = xenithium::arch::dflash_dense_plan(ck, kLayers, 1);
  const auto p4 = xenithium::arch::dflash_dense_plan(ck, kLayers, 4);
  const auto p2 = xenithium::arch::dflash_dense_plan(ck, kLayers, 2);
  int w4r_1 = 0, i8_1 = 0, w4r_4 = 0, i8_4 = 0, bf16_2 = 0;
  std::map<std::string, Store> by_name4;
  for (const auto &sp : p1) {
    if (sp.store == Store::w4r) ++w4r_1;
    if (sp.store == Store::i8) ++i8_1;
  }
  for (const auto &sp : p4) {
    by_name4[sp.name] = sp.store;
    if (sp.store == Store::w4r) ++w4r_4;
    if (sp.store == Store::i8) ++i8_4;
  }
  for (const auto &sp : p2)
    if (sp.store == Store::bf16) ++bf16_2;
  const bool big_w4 = by_name4["layers.0.self_attn.q_proj.weight"] == Store::w4r &&
                      by_name4["layers.0.self_attn.o_proj.weight"] == Store::w4r &&
                      by_name4["layers.0.mlp.gate_proj.weight"] == Store::w4r &&
                      by_name4["layers.0.mlp.down_proj.weight"] == Store::w4r;
  const bool small_i8 = by_name4["fc.weight"] == Store::i8 &&
                        by_name4["candidate_selector.hidden_projection.weight"] == Store::i8 &&
                        by_name4["layers.0.self_attn.k_proj.weight"] == Store::i8 &&
                        by_name4["layers.0.attention_conv.kernel_projection.weight"] == Store::i8 &&
                        by_name4["layers.0.mlp_conv.kernel_projection.weight"] == Store::i8;
  expect(w4r_1 == 0 && i8_1 == 2 + kLayers * 7 && w4r_4 == kLayers * 4 && i8_4 == 2 + kLayers * 3 &&
             bf16_2 == i8_1 && big_w4 && small_i8,
         "dflash_dense_plan: dense_bytes=1 keeps all 37 linears i8; dense_bytes=4 converts 20 big linears (q/o/gate|up/down) to w4r");
  expect(throws_invalid([&] { (void)xenithium::arch::dflash_dense_plan(ck, kLayers, 3); }),
         "dflash_dense_plan: rejects unsupported dense_bytes=3");
  fs::remove_all(dir);
}

void test_start_server_script() {
#ifdef XEN_SOURCE_DIR
  const std::string script = std::string(XEN_SOURCE_DIR) + "/scripts/start-server.sh";
#else
  const std::string script = "scripts/start-server.sh";
#endif
  if (!fs::exists(script)) {
    std::printf("[SKIP] start-server.sh not found at %s\n", script.c_str());
    return;
  }
  expect(run_start_server_dry(script, {}) == 0, "start-server.sh: default dry-run passes unchanged");
  expect(run_start_server_dry(script, {{"XEN_DECODE_WIRE", "bf16"},
                                       {"XEN_DECODE_MOE_WIRE", "bf16"},
                                       {"XEN_MOE_WIRE_BF16", "1"},
                                       {"XEN_DFLASH_WIRE_BF16", "1"},
                                       {"XEN_DEC_OWNER_MIN_ROWS", "16"},
                                       {"XEN_DEC_SKIP_FINAL_RES_SHARE", "1"},
                                       {"XEN_Q38_DRAFTER_INT4", "1"},
                                       {"XEN_HC_PAIR_NORM", "1"}}) == 0 &&
             run_start_server_dry(script, {{"XEN_DEC_OWNER_MIN_ROWS", "12"}}) == 0 &&
             run_start_server_dry(script, {{"XEN_DEC_OWNER_MIN_ROWS", "4"}}) == 0 &&
             run_start_server_dry(script, {{"XEN_DEC_OWNER_MIN_ROWS", "129"}}) == 0,
         "start-server.sh: all valid q38-wins env values pass dry-run");
  bool bad_ok = true;
  for (const auto &kv : std::vector<std::pair<std::string, std::string>>{
           {"XEN_DECODE_WIRE", "i8"},
           {"XEN_DECODE_MOE_WIRE", "i4"},
           {"XEN_MOE_WIRE_BF16", "2"},
           {"XEN_DFLASH_WIRE_BF16", "bf16"},
           {"XEN_DEC_OWNER_MIN_ROWS", "3"},
           {"XEN_DEC_OWNER_MIN_ROWS", "130"},
           {"XEN_DEC_OWNER_MIN_ROWS", "abc"},
           {"XEN_DEC_SKIP_FINAL_RES_SHARE", "yes"},
           {"XEN_Q38_DRAFTER_INT4", "2"},
           {"XEN_HC_PAIR_NORM", "on"}}) {
    bad_ok &= run_start_server_dry(script, {kv}) == 1;
  }
  expect(bad_ok, "start-server.sh: every invalid q38-wins env value rejected with exit 1");
}

// XEN_SLOTS_WIDE (c585): default path unchanged, the env parse, the corrected per-slot VRAM, the refusals
void test_slots_wide() {
  // -- default path: the limits are the shipped ones (16 / 16 / 64) and every launch of 1..16 slots passes at any step budget
  expect(q38::slots_max_for(1, false) == 16 && q38::slots_max_for(2, false) == 16 && q38::slots_max_for(4, false) == 64, "slots: default limits 16 / 16 / 64");
  expect(q38::slots_max_for(1, true) == 32 && q38::slots_max_for(2, true) == 32 && q38::slots_max_for(4, true) == 64, "slots: wide limits 32 / 32 / 64");
  for (int cards : {1, 2})
    for (int sr : {0, 8, 16, 32})
      for (int sl = 1; sl <= 16; ++sl) expect(q38::slots_problem(sl, cards, sr, false).empty() && q38::slots_problem(sl, cards, sr, true).empty(), "slots: 1..16 fine as before, flag or not");
  for (int sl = 1; sl <= 64; ++sl) expect(q38::slots_problem(sl, 4, 64, false).empty() && q38::slots_problem(sl, 4, 0, false).empty(), "slots: four cards 1..64 unchanged");
  expect(!q38::slots_problem(65, 4, 64, false).empty() && !q38::slots_problem(0, 4, 64, false).empty(), "slots: four cards refuse 0 and 65 as before");
  // -- the env parse: read ONLY for more than 16 slots on one or two cards; anything else never throws, whatever the value
  for (const char *v : {static_cast<const char *>(nullptr), "", "0", "1", "yes", "2", " 1", "true"}) {
    for (int sl : {1, 4, 16}) expect(!q38::slots_wide_on(sl, 1, v) && !q38::slots_wide_on(sl, 2, v), "env: 16 slots or fewer never read the variable (no throw, off)");
    for (int sl : {1, 16, 17, 32, 64}) expect(!q38::slots_wide_on(sl, 4, v), "env: four cards never read the variable (no throw, off)");
  }
  expect(!q38::slots_wide_on(17, 1, nullptr) && !q38::slots_wide_on(24, 2, "") && !q38::slots_wide_on(32, 1, "0"), "env: unset, empty and 0 are off");
  expect(q38::slots_wide_on(17, 1, "1") && q38::slots_wide_on(24, 2, "1") && q38::slots_wide_on(32, 1, "1"), "env: 1 is on for 17..32 slots on one or two cards");
  for (const char *v : {"yes", "2", " 1", "true", "01"}) expect(throws_invalid([&] { (void)q38::slots_wide_on(24, 1, v); }), "env: a value other than 0 / 1 is refused with 17+ slots on one or two cards");
  expect(q38::slots_wide_on(33, 1, "1") && q38::slots_problem(33, 1, 32, true).find("slots 1..32") == 0, "env: 33 slots stay refused with the flag (limit 32)");
  // -- the refusals (every path that reads slots uses these): limit, step budget, message names the way out
  for (int cards : {1, 2}) {
    for (int sl = 17; sl <= 64; ++sl) expect(!q38::slots_problem(sl, cards, 32, false).empty(), "refusal: 17+ refused without the flag");
    for (int sl = 17; sl <= 32; ++sl) expect(q38::slots_problem(sl, cards, 32, true).empty(), "refusal: 17..32 pass with the flag and 32-row steps");
    for (int sl = 33; sl <= 64; ++sl) expect(!q38::slots_problem(sl, cards, 32, true).empty(), "refusal: 33+ refused on one / two cards");
    for (int sr : {0, 8, 16}) expect(!q38::slots_problem(24, cards, sr, true).empty() && !q38::slots_problem(17, cards, sr, true).empty(), "refusal: 17+ with 16-row (or narrower, or unset) steps refused");
    expect(q38::slots_problem(24, cards, 16, true).find("--step-rows 32") != std::string::npos, "refusal: the step-rows message names --step-rows 32");
    expect(q38::slots_problem(24, cards, 32, false).find("XEN_SLOTS_WIDE=1") != std::string::npos, "refusal: the limit message names XEN_SLOTS_WIDE=1");
    expect(q38::slots_problem(24, cards, 20, true).empty() && q38::slots_problem(24, cards, 64, true).empty(), "refusal: a step budget above 16 rounds to 32 or more and passes");
  }
  // -- the per-slot VRAM, counted from the allocations (Qwen4-35B-A3B: tests/data/qwen4/config.json, DFlash2 5 layers).
  //    TP1 with the drafter: GDN S 2 MiB + windows per linear layer x 30, pending logs 8 rows, rings; every number by hand.
  q38::SlotVramSpec sp;
  sp.cards = 1, sp.has_dflash = true;
  const auto t1 = q38::compute_slot_vram(sp);
  expect(t1.gdn_state == 30u * (2097152u + 98304u), "vram: TP1 GDN state per slot 65,863,680 B (30 x (2 MiB S + 96 KiB windows))");
  expect(t1.gdn_pending == 30u * 2u * (8u * 12288u * 4u + 8u * 64u * 4u), "vram: TP1 GDN pending logs per slot (8 rows with the drafter) 23,715,840 B");
  expect(t1.qsa == 10u * 16u * 128u * 2u + 4096u * 4u && t1.ple == 32u * 4u * 2048u * 2u, "vram: TP1 QSA ring + page-table row, PLE ring");
  expect(t1.dflash_ring == 5u * 2u * 2176u * 2u * 128u * 2u && t1.dflash_backlog == 64u * 10240u * 2u + 48u, "vram: TP1 DFlash rings 11,141,120 B and backlog");
  expect(t1.total == 102613040u, "vram: TP1 with the drafter 102,613,040 B per slot (0.096 GiB), not the fitted 0.0525 GiB");
  expect(static_cast<double>(t1.total) / 1073741824.0 > 0.09 && static_cast<double>(t1.total) / 1073741824.0 < 0.10, "vram: TP1 about 0.096 GiB");
  sp.cards = 2;
  const auto t2 = q38::compute_slot_vram(sp);
  expect(t2.gdn_state == 30u * (1048576u + 49152u) && t2.gdn_pending == 30u * 2u * (8u * 6144u * 4u + 8u * 32u * 4u), "vram: TP2 GDN halves with the heads");
  expect(t2.dflash_ring == 5u * 2u * 2176u * 1u * 128u * 2u && t2.dflash_backlog == 64u * 5120u * 2u + 48u, "vram: TP2 DFlash ring takes one kv head, backlog half the columns");
  expect(t2.total == 51597360u, "vram: TP2 with the drafter 51,597,360 B per slot (0.048 GiB)");
  sp.cards = 1, sp.has_dflash = false;
  const auto n1 = q38::compute_slot_vram(sp);
  expect(n1.dflash_ring == 0 && n1.dflash_backlog == 0 && n1.gdn_pending == 30u * 2u * (4u * 12288u * 4u + 4u * 64u * 4u) && n1.total == 78303232u, "vram: TP1 without the drafter: 4-row pending logs, no rings, 78,303,232 B");
  expect(t1.total > n1.total && t1.total > 2 * t2.total - 2 * 1310768u, "vram: more with the drafter; TP1 about twice TP2");
  sp.cards = 1, sp.has_dflash = true, sp.context = 1048576;
  expect(q38::compute_slot_vram(sp).qsa == 10u * 16u * 128u * 2u + 16384u * 4u, "vram: the page-table row follows the context (1M: 16,384 pages)");
  // -- the default path never reaches the variable: no direct parse of XEN_SLOTS_WIDE anywhere in src/ (only through slots_wide_on)
#ifdef XEN_SOURCE_DIR
  for (const char *f : {"/src/arch/qwen38/model.cpp", "/src/arch/qwen38/serve.cpp"}) {
    std::ifstream in(std::string(XEN_SOURCE_DIR) + f);
    const std::string txt((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
    expect(!txt.empty() && txt.find("parse_dec_flag(\"XEN_SLOTS_WIDE\"") == std::string::npos && txt.find("slots_wide_on(") != std::string::npos, "source: XEN_SLOTS_WIDE is read only through slots_wide_on");
    if (std::string_view(f).find("model.cpp") != std::string_view::npos)
      expect(txt.find("\"qwen38 model: slots 1..\" + std::to_string(slots_hi) + \" (\" + std::to_string(nc_) + \" cards)\"") != std::string::npos, "source: the Model's slots refusal keeps its text");
  }
#endif
}

}  // namespace

int main() {
  test_slots_wide();
  test_moe_wire_ref();
  test_decode_tuning();
  test_cli_options();
  test_dflash_int4_plan();
  test_start_server_script();
  std::printf("%s: %d checks, %d failures\n", g_failures ? "FAIL" : "PASS", g_checks, g_failures);
  return g_failures ? 1 : 0;
}
