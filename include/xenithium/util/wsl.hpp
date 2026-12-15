// Xenithium · WSL2 mode: telling that the engine runs in Windows' Linux VM (the card reached through /dev/dxg, the
// GPU paravirtualization device, with no xe driver), and the memory budget it uses there.
// Header-only and host-only (no SYCL / Level Zero), like util/cards.hpp: the rt layer (l0::vram_state), the server's
// option check and the host gate read the same rules.
//
// Why a mode (a Reddit r/IntelArc user's WSL2 report: Windows 11 + WSL2, Docker, Ubuntu 24.04, an Arc Pro B60 24 GB,
// Level Zero through /dev/dxg, no xe driver; docs/wsl.md):
//   1. sysman cannot read free device memory there ("sysman free VRAM unavailable"), so every budget that reads it
//      (the hot-expert count, an auto KV pool) had to be set by hand. 9,500 of 10,240 hot experts worked at a 128K
//      context, all 10,240 ended in DEVICE_LOST, 8,500 was safe with vision on.
//   2. An allocation past the card's memory does not fail under WSL: Windows backs it with shared system memory, so a
//      too-big KV pool (the 1M-token default) ran at 20-44 tok/s instead of 270+.
//   3. After about 4 minutes idle Windows pages the card's memory out, and replies come back as garbage ("!!!!!")
//      until a restart; a 1-token request every 45 s kept it from happening.
// What the mode changes: (1) l0::vram_state budgets from Level Zero's total memory (which WSL still reports), less
// what this process allocated and a margin (wsl_vram_estimate below); (2) scripts/start-server.sh caps the context and
// the KV pool at 128K tokens unless told otherwise; (3) the server sends itself a 1-token request when idle
// (server::Config::idle_touch_ms) and checks its answer. Off everywhere else; nothing changes on native Linux.
// Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#pragma once

#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <fstream>
#include <sstream>
#include <string>
#include <string_view>
#include <sys/stat.h>

#include "xenithium/util/cards.hpp"

namespace xenithium::util {

// ---- the XEN_WSL setting: auto (unset, empty, "auto") | on ("1", "on") | off ("0", "off") --------------------------
enum class WslSetting { automatic, on, off, invalid };

inline WslSetting wsl_setting_of(std::string_view v) {
  if (v.empty() || v == "auto") return WslSetting::automatic;
  if (v == "1" || v == "on") return WslSetting::on;
  if (v == "0" || v == "off") return WslSetting::off;
  return WslSetting::invalid;
}
inline std::string_view wsl_setting_text() {
  const char *v = std::getenv("XEN_WSL");
  return v ? std::string_view(v) : std::string_view();
}
inline bool wsl_setting_valid(std::string_view v) { return wsl_setting_of(v) != WslSetting::invalid; }

// ---- detection --------------------------------------------------------------------------------------------------------
struct WslProbe {
  bool wsl = false;  // the mode applies
  bool microsoft_kernel = false;  // /proc/version names Microsoft's WSL kernel
  bool dxg = false;  // /dev/dxg exists (the GPU paravirtualization device: WSL2 only)
  bool xe = false;  // the xe driver is loaded (/sys/module/xe): a native Linux card
  std::string why;  // the signals, for the log line ("/dev/dxg, Microsoft kernel, no xe driver")
};

inline bool wsl_path_exists(const std::string &p) {
  struct stat st {};
  return ::stat(p.c_str(), &st) == 0;
}

// The machine's signals under `root` ("" = this machine; a test's fake tree otherwise). WSL2 mode = /dev/dxg is there
// and either the kernel is Microsoft's or no xe driver is loaded: a native Linux box never has /dev/dxg, and in WSL the
// card is only reachable through it.
inline WslProbe wsl_probe(const std::string &root = "") {
  WslProbe p;
  {
    std::ifstream f(root + "/proc/version");
    std::stringstream ss;
    ss << f.rdbuf();
    std::string v = ss.str();
    std::transform(v.begin(), v.end(), v.begin(), [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    p.microsoft_kernel = v.find("microsoft") != std::string::npos || v.find("wsl") != std::string::npos;
  }
  p.dxg = wsl_path_exists(root + "/dev/dxg");
  p.xe = wsl_path_exists(root + "/sys/module/xe");
  p.wsl = p.dxg && (p.microsoft_kernel || !p.xe);
  std::string w;
  auto add = [&w](const char *s) { w += w.empty() ? s : std::string(", ") + s; };
  if (p.dxg) add("/dev/dxg");
  if (p.microsoft_kernel) add("Microsoft kernel");
  add(p.xe ? "xe driver loaded" : "no xe driver");
  p.why = w;
  return p;
}

// The mode under a setting (XEN_WSL's text) and a probe root: on / off as set, auto = the probe. An invalid value is
// auto here (kernels must not throw); the server refuses it at start (wsl_setting_valid).
inline bool wsl_mode_of(std::string_view setting, const std::string &root = "") {
  switch (wsl_setting_of(setting)) {
    case WslSetting::on: return true;
    case WslSetting::off: return false;
    default: return wsl_probe(root).wsl;
  }
}

// This process: decided once (the server sets XEN_WSL from --wsl before anything reads it).
inline bool wsl_mode() {
  static const bool on = wsl_mode_of(wsl_setting_text());
  return on;
}

// ---- the memory budget ----------------------------------------------------------------------------------------------
// The margin the estimate keeps below Level Zero's total besides what this process allocated: what the allocation count
// does not see (the SYCL runtime's own buffers, kernel binaries, the kernels' scratch) and what Windows itself keeps on
// the card (a desktop on that card's outputs). XEN_WSL_VRAM_MARGIN_GIB in [0, 16] overrides it; anything else = the
// default. Level Zero's total is already below sysman's size (a B70: 30.30 vs 31.89 GiB), so the estimate sits about
// 1.6 GiB + this margin under what native Linux would read: on one 24 GB card that is roughly 1,000-1,600 fewer hot
// experts than a native load with the same settings (docs/wsl.md has the arithmetic and how to raise it by hand).
inline constexpr double kWslVramMarginGib = 1.0;

inline double wsl_margin_gib_of(std::string_view v) {
  if (v.empty()) return kWslVramMarginGib;
  for (const char c : v)
    if (!((c >= '0' && c <= '9') || c == '.')) return kWslVramMarginGib;
  const std::string s(v);
  char *end = nullptr;
  const double g = std::strtod(s.c_str(), &end);
  if (end == s.c_str() || *end != '\0' || !std::isfinite(g) || g < 0.0 || g > 16.0) return kWslVramMarginGib;
  return g;
}
inline double wsl_margin_gib() {
  const char *v = std::getenv("XEN_WSL_VRAM_MARGIN_GIB");
  return wsl_margin_gib_of(v ? std::string_view(v) : std::string_view());
}

struct WslVram {
  uint64_t size = 0;  // the card's memory as budgeted: Level Zero's total, at most the card table's figure
  uint64_t free = 0;  // size - used - margin (0 when that is negative)
  bool capped = false;  // Level Zero reported more than the card table's figure (shared memory counted): cut to it
};

// The free-memory estimate under WSL, where sysman reads none. `l0_total` = zeDeviceGetMemoryProperties' total for the
// device; `spec` = the identified card (nullptr = unknown: the total is taken as it is); `used` = the device memory this
// process holds (l0::device_bytes_in_use); `margin_gib` = wsl_margin_gib(). A total larger than the card table's
// Level Zero figure (some drivers count the shared system memory Windows lends) is cut to the table's, so the estimate
// never budgets memory the card does not have.
inline WslVram wsl_vram_estimate(uint64_t l0_total, const CardSpec *spec, uint64_t used, double margin_gib) {
  WslVram out;
  out.size = l0_total;
  if (spec && spec->l0_gib > 0) {
    const auto cap = static_cast<uint64_t>(spec->l0_gib * 1073741824.0);
    if (out.size > cap) {
      out.size = cap;
      out.capped = true;
    }
  }
  const auto margin = static_cast<uint64_t>(std::max(0.0, margin_gib) * 1073741824.0);
  out.free = out.size > used + margin ? out.size - used - margin : 0;
  return out;
}

// XEN_WSL_ESTIMATE=1: a test switch. With WSL2 mode on, l0::vram_state uses the estimate even where sysman reads the
// card, so the estimate's choices can be compared with sysman's on a native Linux card. Off (unset, empty, 0) otherwise.
inline bool wsl_estimate_forced() {
  const char *v = std::getenv("XEN_WSL_ESTIMATE");
  return v && v[0] != '\0' && std::string_view(v) != "0";
}

// ---- the idle keep-alive --------------------------------------------------------------------------------------------
// The server's default interval in WSL mode: a 1-token internal request after this many idle seconds (the report's
// 45 s worked against a page-out after about 4 minutes; 30 s leaves room). 0 elsewhere.
inline constexpr int kWslKeepaliveS = 30;

// ---- the garbage-reply guard ----------------------------------------------------------------------------------------
// A reply of `count` copies of one token whose text is punctuation only (the report's "!!!!!") is what paged-out memory
// produced; the server logs a loud warning (and counts it) when it sees one this long. A real answer of 32 identical
// punctuation tokens in a row is rare enough for a log line.
inline constexpr int kGarbageRunTokens = 32;
inline bool punctuation_only(std::string_view text) {
  bool any = false;
  for (const unsigned char c : text) {
    if (c == ' ' || c == '\n' || c == '\t' || c == '\r') continue;
    if (c >= 0x80 || !std::ispunct(c)) return false;
    any = true;
  }
  return any;
}

}  // namespace xenithium::util
