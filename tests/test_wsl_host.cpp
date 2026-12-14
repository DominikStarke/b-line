// tests/test_wsl_host.cpp — WSL2 mode without a GPU (util/wsl.hpp, docs/wsl.md).
//
// A Reddit r/IntelArc user's WSL2 report (Windows 11 + WSL2, Docker, an Arc Pro B60 24 GB through /dev/dxg, no xe driver)
// found: sysman reads no free VRAM there (the hot-expert count had to be set by hand), an oversized KV pool spills into
// Windows' shared memory silently, and after ~4 minutes idle Windows pages the card's memory out and replies come back as
// garbage ("!!!!!") until a restart (a 1-token request every 45 s prevented it). This gate checks, on the host:
//   - the detection rules over fake trees (/proc/version, /dev/dxg, /sys/module/xe) and the XEN_WSL setting;
//   - the free-memory estimate l0::vram_state uses there (Level Zero's total, cut to the card table's figure, less what the
//     process holds and the margin) and XEN_WSL_VRAM_MARGIN_GIB's parse;
//   - --wsl / --wsl-keepalive-s and their env fallbacks through the server's own command line (server_cli::parse);
//   - the server's idle keep-alive end to end over a scripted engine: off by default, a greedy 1-token request of a fixed
//     prompt after the idle time, none while a request runs, a loud warning + counter when its answer changes;
//   - the garbage-reply guard: one punctuation token 32 times in a row is counted, ordinary text is not.
// Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#include <algorithm>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <cstdlib>
#include <deque>
#include <filesystem>
#include <fstream>
#include <functional>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include <unistd.h>

#include "xenithium/core/engine.hpp"
#include "xenithium/serve/options.hpp"
#include "xenithium/server/server.hpp"
#include "xenithium/text/tokenizer.hpp"
#include "xenithium/util/cards.hpp"
#include "xenithium/util/http.hpp"
#include "xenithium/util/json.hpp"
#include "xenithium/util/wsl.hpp"

#include "../tools/server/options.hpp"

namespace {

namespace core = xenithium::core;
namespace util = xenithium::util;
namespace json = xenithium::json;
namespace fs = std::filesystem;

int failures = 0;

void expect(bool ok, const std::string &what) {
  std::fprintf(stderr, "  %s %s\n", ok ? "ok  " : "FAIL", what.c_str());
  if (!ok) ++failures;
}

struct EnvGuard {
  std::string name;
  bool had = false;
  std::string old;
  EnvGuard(std::string n, const char *v) : name(std::move(n)) {
    const char *o = std::getenv(name.c_str());
    had = o != nullptr;
    if (had) old = o;
    if (v) setenv(name.c_str(), v, 1);
    else unsetenv(name.c_str());
  }
  ~EnvGuard() {
    if (had) setenv(name.c_str(), old.c_str(), 1);
    else unsetenv(name.c_str());
  }
};

// ---------------------------------------------------------------- detection

fs::path fake_tree(const std::string &name, const char *version, bool dxg, bool xe) {
  const fs::path r = fs::temp_directory_path() / ("xen-test-wsl-" + std::to_string(::getpid()) + "-" + name);
  fs::remove_all(r);
  fs::create_directories(r / "proc");
  fs::create_directories(r / "dev");
  fs::create_directories(r / "sys/module");
  if (version) std::ofstream(r / "proc/version") << version;
  if (dxg) std::ofstream(r / "dev/dxg") << "";
  if (xe) fs::create_directories(r / "sys/module/xe");
  return r;
}

void test_detection() {
  std::fprintf(stderr, "detection\n");
  const char *wsl_kernel = "Linux version 6.6.87.2-microsoft-standard-WSL2 (root@x) (gcc 11.2.0) #1 SMP PREEMPT_DYNAMIC\n";
  const char *native = "Linux version 7.0.0-44-generic (buildd@lcy02) (x86_64-linux-gnu-gcc-15 15.2.0) #44-Ubuntu SMP\n";
  {
    const auto r = fake_tree("wsl", wsl_kernel, true, false);
    const util::WslProbe p = util::wsl_probe(r.string());
    expect(p.wsl && p.dxg && p.microsoft_kernel && !p.xe, "WSL2 (Microsoft kernel, /dev/dxg, no xe): WSL2 mode");
    expect(p.why == "/dev/dxg, Microsoft kernel, no xe driver", "the reason names the signals: " + p.why);
    fs::remove_all(r);
  }
  {
    const auto r = fake_tree("dxg-noxe", native, true, false);
    expect(util::wsl_probe(r.string()).wsl, "/dev/dxg and no xe driver (a kernel that does not say Microsoft): WSL2 mode");
    fs::remove_all(r);
  }
  {
    const auto r = fake_tree("dxg-xe", native, true, true);
    expect(!util::wsl_probe(r.string()).wsl, "/dev/dxg beside a loaded xe driver on a native kernel: not WSL2 mode");
    fs::remove_all(r);
  }
  {
    const auto r = fake_tree("native", native, false, true);
    const util::WslProbe p = util::wsl_probe(r.string());
    expect(!p.wsl && !p.dxg && p.xe, "native Linux (xe driver, no /dev/dxg): not WSL2 mode");
    fs::remove_all(r);
  }
  {
    const auto r = fake_tree("wsl-nogpu", wsl_kernel, false, false);
    expect(!util::wsl_probe(r.string()).wsl, "WSL2 kernel without /dev/dxg (no GPU paravirtualization): not WSL2 mode");
    fs::remove_all(r);
  }
  {
    const auto r = fake_tree("empty", nullptr, false, false);
    expect(!util::wsl_probe(r.string()).wsl, "no /proc/version, nothing else: not WSL2 mode");
    // the setting decides over the probe
    expect(util::wsl_mode_of("on", r.string()) && util::wsl_mode_of("1", r.string()), "XEN_WSL=on / 1 forces the mode on");
    expect(!util::wsl_mode_of("auto", r.string()) && !util::wsl_mode_of("", r.string()), "auto / empty follows the probe (off here)");
    fs::remove_all(r);
  }
  {
    const auto r = fake_tree("wsl2", wsl_kernel, true, false);
    expect(!util::wsl_mode_of("off", r.string()) && !util::wsl_mode_of("0", r.string()), "XEN_WSL=off / 0 forces the mode off on WSL2");
    expect(util::wsl_mode_of("auto", r.string()), "auto follows the probe (on here)");
    expect(util::wsl_mode_of("bogus", r.string()), "an invalid value is auto here (refused by the server's option check)");
    fs::remove_all(r);
  }
  expect(util::wsl_setting_valid("auto") && util::wsl_setting_valid("") && util::wsl_setting_valid("on") && util::wsl_setting_valid("off") &&
             util::wsl_setting_valid("1") && util::wsl_setting_valid("0") && !util::wsl_setting_valid("yes") && !util::wsl_setting_valid("2"),
         "XEN_WSL takes auto / on / off / 1 / 0 / empty, nothing else");
}

// ---------------------------------------------------------------- the memory estimate

void test_estimate() {
  std::fprintf(stderr, "memory estimate\n");
  constexpr uint64_t G = 1073741824ull;
  const util::CardSpec *b60 = util::card_by_key("b60");
  const util::CardSpec *b70 = util::card_by_key("b70");
  const auto l0_b60 = static_cast<uint64_t>(b60->l0_gib * G);
  {
    const util::WslVram e = util::wsl_vram_estimate(l0_b60, b60, 10 * G, 1.0);
    expect(e.size == l0_b60 && !e.capped && e.free == l0_b60 - 11 * G, "B60: free = Level Zero's total - held - margin (22.30 - 10 - 1 GiB)");
  }
  {
    const util::WslVram e = util::wsl_vram_estimate(60 * G, b60, 0, 1.0);
    expect(e.capped && e.size == l0_b60 && e.free == l0_b60 - G, "a total that counts shared memory (60 GiB on a B60) is cut to the card table's 22.30 GiB");
  }
  {
    const util::WslVram e = util::wsl_vram_estimate(60 * G, nullptr, 0, 1.0);
    expect(!e.capped && e.size == 60 * G, "an unknown card: the total is taken as reported");
  }
  {
    const util::WslVram e = util::wsl_vram_estimate(l0_b60, b60, 22 * G, 1.0);
    expect(e.free == 0, "held + margin past the total: 0 free, never wraps around");
  }
  {
    const auto l0_b70 = static_cast<uint64_t>(b70->l0_gib * G);
    const util::WslVram e = util::wsl_vram_estimate(l0_b70, b70, 0, 0.0);
    expect(e.free == l0_b70 && e.size == l0_b70, "margin 0: the whole Level Zero total (a B70: 30.30 GiB)");
  }
  expect(util::wsl_margin_gib_of("") == util::kWslVramMarginGib && util::kWslVramMarginGib == 1.0, "margin default 1.0 GiB (unset / empty)");
  expect(util::wsl_margin_gib_of("2.5") == 2.5 && util::wsl_margin_gib_of("0") == 0.0 && util::wsl_margin_gib_of("16") == 16.0, "margin 2.5 / 0 / 16 taken");
  expect(util::wsl_margin_gib_of("17") == 1.0 && util::wsl_margin_gib_of("-1") == 1.0 && util::wsl_margin_gib_of("abc") == 1.0 &&
             util::wsl_margin_gib_of("1e3") == 1.0,
         "margin outside 0..16 or not a plain number: the default");
  {
    EnvGuard g("XEN_WSL_VRAM_MARGIN_GIB", "1.5");
    expect(util::wsl_margin_gib() == 1.5, "XEN_WSL_VRAM_MARGIN_GIB=1.5 read from the environment");
  }
  expect(util::punctuation_only("!!!!") && util::punctuation_only(" !! \n") && util::punctuation_only("?"), "punctuation only: !!!! / ' !! ' / ?");
  expect(!util::punctuation_only("a!") && !util::punctuation_only("") && !util::punctuation_only("  ") && !util::punctuation_only("\xe2\x80\xa6") &&
             !util::punctuation_only("42"),
         "not punctuation only: letters, empty, spaces, non-ASCII, digits");
  expect(util::kWslKeepaliveS == 30 && util::kGarbageRunTokens == 32, "defaults: keep-alive 30 s, garbage run 32 tokens");
  {
    EnvGuard g("XEN_WSL_ESTIMATE", nullptr);
    const bool off_unset = !util::wsl_estimate_forced();
    setenv("XEN_WSL_ESTIMATE", "0", 1);
    const bool off_zero = !util::wsl_estimate_forced();
    setenv("XEN_WSL_ESTIMATE", "1", 1);
    expect(off_unset && off_zero && util::wsl_estimate_forced(), "XEN_WSL_ESTIMATE (the Linux test switch): unset / 0 off, 1 on");
  }
}

// ---------------------------------------------------------------- the command line

int parse_argv(std::vector<const char *> argv, xenithium::serve::Options &o) {
  argv.insert(argv.begin() + 1, {"/tmp"});
  argv.insert(argv.begin() + 1, {"--model"});
  argv.push_back(nullptr);
  return xenithium::server_cli::parse(static_cast<int>(argv.size() - 1), const_cast<char **>(argv.data()), o);
}
constexpr int GO_ON = -1;

void test_options() {
  std::fprintf(stderr, "options\n");
  EnvGuard a("XEN_WSL", nullptr), b("XEN_WSL_KEEPALIVE_S", nullptr);
  {
    xenithium::serve::Options o;
    expect(parse_argv({"xenithium-server"}, o) == GO_ON && o.wsl == "auto" && o.wsl_keepalive_s == -1, "defaults: --wsl auto, --wsl-keepalive-s -1 (30 in WSL2 mode, off elsewhere)");
  }
  {
    xenithium::serve::Options o;
    expect(parse_argv({"xenithium-server", "--wsl", "on", "--wsl-keepalive-s", "45"}, o) == GO_ON && o.wsl == "on" && o.wsl_keepalive_s == 45, "--wsl on --wsl-keepalive-s 45");
  }
  {
    xenithium::serve::Options o;
    expect(parse_argv({"xenithium-server", "--wsl", "off", "--wsl-keepalive-s", "0"}, o) == GO_ON && o.wsl == "off" && o.wsl_keepalive_s == 0, "--wsl off --wsl-keepalive-s 0");
  }
  {
    xenithium::serve::Options o;
    expect(parse_argv({"xenithium-server", "--wsl", "maybe"}, o) == 2, "--wsl maybe: refused (exit 2)");
  }
  {
    xenithium::serve::Options o;
    expect(parse_argv({"xenithium-server", "--wsl-keepalive-s", "-5"}, o) == 2, "--wsl-keepalive-s -5: refused");
  }
  {
    xenithium::serve::Options o;
    expect(parse_argv({"xenithium-server", "--wsl-keepalive-s", "3601"}, o) == 2, "--wsl-keepalive-s 3601: refused (1..3600 or 0)");
  }
  {
    EnvGuard e("XEN_WSL", "1"), k("XEN_WSL_KEEPALIVE_S", "20");
    xenithium::serve::Options o;
    expect(parse_argv({"xenithium-server"}, o) == GO_ON && o.wsl == "1" && o.wsl_keepalive_s == 20, "env: XEN_WSL=1 XEN_WSL_KEEPALIVE_S=20 taken without the flags");
  }
  {
    EnvGuard e("XEN_WSL", "1"), k("XEN_WSL_KEEPALIVE_S", "20");
    xenithium::serve::Options o;
    expect(parse_argv({"xenithium-server", "--wsl", "off", "--wsl-keepalive-s", "0"}, o) == GO_ON && o.wsl == "off" && o.wsl_keepalive_s == 0,
           "the flags win over XEN_WSL / XEN_WSL_KEEPALIVE_S");
  }
  {
    EnvGuard k("XEN_WSL_KEEPALIVE_S", "0");
    xenithium::serve::Options o;
    expect(parse_argv({"xenithium-server"}, o) == GO_ON && o.wsl_keepalive_s == 0, "XEN_WSL_KEEPALIVE_S=0 is off (not unset)");
  }
  {
    EnvGuard k("XEN_WSL_KEEPALIVE_S", "soon");
    xenithium::serve::Options o;
    expect(parse_argv({"xenithium-server"}, o) == 2, "XEN_WSL_KEEPALIVE_S=soon: refused");
  }
  {
    EnvGuard e("XEN_WSL", "yes");
    xenithium::serve::Options o;
    expect(parse_argv({"xenithium-server"}, o) == 2, "XEN_WSL=yes: refused");
  }
}

// ---------------------------------------------------------------- the server over a scripted engine

// Every request: `reply` tokens (8 per event, `step_ms` apart) up to max_tokens, then finish length. A 1-token request
// answers the next of `touch_answers` (the last one again when they run out).
struct ScriptEngine final : core::Engine {
  struct Sub {
    uint64_t id;
    std::vector<int32_t> prompt;
    core::SamplingParams sp;
    std::chrono::steady_clock::time_point at;
  };
  core::ModelInfo info;
  core::EventSink *sink = nullptr;
  std::thread th;
  std::mutex mu;
  std::condition_variable cv;
  std::deque<Sub> queue;
  std::vector<Sub> subs;
  bool stopping = false;
  int32_t reply = 'a';
  int step_ms = 1;
  std::vector<int32_t> touch_answers = {'A'};
  size_t touch_next = 0;
  std::atomic<int> running{0};
  std::vector<std::pair<std::chrono::steady_clock::time_point, std::chrono::steady_clock::time_point>> busy;  // a request's [start, end]

  ScriptEngine() {
    info.name = "test-model";
    info.max_model_len = 4096;
  }
  ~ScriptEngine() override { stop(); }
  void start(core::EventSink *s) override {
    sink = s;
    th = std::thread([this] { loop(); });
  }
  void stop() override {
    {
      std::lock_guard<std::mutex> lk(mu);
      stopping = true;
    }
    cv.notify_all();
    if (th.joinable()) th.join();
  }
  void submit(uint64_t id, std::vector<int32_t> prompt, const core::SamplingParams &p) override {
    std::lock_guard<std::mutex> lk(mu);
    Sub s{id, std::move(prompt), p, std::chrono::steady_clock::now()};
    subs.push_back(s);
    queue.push_back(std::move(s));
    cv.notify_all();
  }
  void cancel(uint64_t) override {}
  core::Stats stats() const override { return {}; }
  const core::ModelInfo &model() const override { return info; }

  void loop() {
    while (true) {
      Sub s;
      {
        std::unique_lock<std::mutex> lk(mu);
        cv.wait(lk, [&] { return stopping || !queue.empty(); });
        if (stopping) return;
        s = std::move(queue.front());
        queue.pop_front();
      }
      const auto t0 = std::chrono::steady_clock::now();
      if (s.sp.max_tokens == 1) {
        int32_t a;
        {
          std::lock_guard<std::mutex> lk(mu);
          a = touch_answers[std::min(touch_next, touch_answers.size() - 1)];
          ++touch_next;
        }
        core::Event e;
        e.id = s.id;
        e.n = 1;
        e.tokens[0] = a;
        e.finish = core::Finish::length;
        e.cached_tokens = 0;
        sink->on_events(&e, 1);
        continue;
      }
      running.fetch_add(1);
      int left = s.sp.max_tokens;
      bool first = true;
      while (left > 0) {
        std::this_thread::sleep_for(std::chrono::milliseconds(step_ms));
        core::Event e;
        e.id = s.id;
        e.n = static_cast<uint8_t>(std::min(left, 8));
        for (int i = 0; i < e.n; ++i) e.tokens[i] = reply;
        left -= e.n;
        e.finish = left > 0 ? core::Finish::none : core::Finish::length;
        e.cached_tokens = first ? 0 : -1;
        first = false;
        sink->on_events(&e, 1);
      }
      {
        std::lock_guard<std::mutex> lk(mu);
        busy.push_back({t0, std::chrono::steady_clock::now()});
      }
      running.fetch_sub(1);
    }
  }
  std::vector<Sub> touches() {
    std::lock_guard<std::mutex> lk(mu);
    std::vector<Sub> out;
    for (const auto &s : subs)
      if (s.sp.max_tokens == 1) out.push_back(s);
    return out;
  }
};

// a byte-level tokenizer (token id = byte), as tests/test_server.cpp writes it
std::string byte_char(int b) {
  // GPT-2's byte-to-unicode map
  static std::vector<int> map = [] {
    std::vector<int> bs, cs;
    for (int i = '!'; i <= '~'; ++i) bs.push_back(i);
    for (int i = 0xA1; i <= 0xAC; ++i) bs.push_back(i);
    for (int i = 0xAE; i <= 0xFF; ++i) bs.push_back(i);
    cs = bs;
    int n = 0;
    for (int i = 0; i < 256; ++i)
      if (std::find(bs.begin(), bs.end(), i) == bs.end()) {
        bs.push_back(i);
        cs.push_back(256 + n++);
      }
    std::vector<int> m(256);
    for (size_t i = 0; i < bs.size(); ++i) m[static_cast<size_t>(bs[i])] = cs[i];
    return m;
  }();
  const int c = map[static_cast<size_t>(b)];
  std::string s;
  if (c < 0x80) s += static_cast<char>(c);
  else if (c < 0x800) {
    s += static_cast<char>(0xC0 | (c >> 6));
    s += static_cast<char>(0x80 | (c & 0x3F));
  } else {
    s += static_cast<char>(0xE0 | (c >> 12));
    s += static_cast<char>(0x80 | ((c >> 6) & 0x3F));
    s += static_cast<char>(0x80 | (c & 0x3F));
  }
  return s;
}

std::string write_tokenizer_dir() {
  const auto dir = fs::temp_directory_path() / ("xen-test-wsl-tok-" + std::to_string(::getpid()));
  fs::create_directories(dir);
  std::string v = "{";
  for (int b = 0; b < 256; ++b) {
    if (b) v += ",";
    json::write_string(byte_char(b), v);
    v += ":" + std::to_string(b);
  }
  v += "}";
  // the same document as tests/test_server.cpp's (GPT-2's split regex, then byte level), without added tokens
  const std::string re =
      "(?i:'s|'t|'re|'ve|'m|'ll|'d)|[^\\\\r\\\\n\\\\p{L}\\\\p{N}]?\\\\p{L}+|\\\\p{N}| ?[^\\\\s\\\\p{L}\\\\p{N}]+[\\\\r\\\\n]*|\\\\s*[\\\\r\\\\n]+|\\\\s+(?!\\\\S)|\\\\s+";
  const std::string j = "{\"version\":\"1.0\",\"truncation\":null,\"padding\":null,\"added_tokens\":[]"
                        ",\"normalizer\":{\"type\":\"NFC\"},\"pre_tokenizer\":{\"type\":\"Sequence\",\"pretokenizers\":[{\"type\":\"Split\",\"pattern\":{\"Regex\":\"" + re +
                        "\"},\"behavior\":\"Isolated\",\"invert\":false},{\"type\":\"ByteLevel\",\"add_prefix_space\":false,\"trim_offsets\":true,\"use_regex\":false}]}"
                        ",\"post_processor\":{\"type\":\"ByteLevel\",\"add_prefix_space\":false,\"trim_offsets\":false,\"use_regex\":false}"
                        ",\"decoder\":{\"type\":\"ByteLevel\",\"add_prefix_space\":true,\"trim_offsets\":true,\"use_regex\":true}"
                        ",\"model\":{\"type\":\"BPE\",\"dropout\":null,\"unk_token\":null,\"continuing_subword_prefix\":\"\",\"end_of_word_suffix\":\"\","
                        "\"fuse_unk\":false,\"byte_fallback\":false,\"ignore_merges\":false,\"vocab\":" + v + ",\"merges\":[]}}";
  std::ofstream(dir / "tokenizer.json") << j;
  return dir.string();
}

struct Running {
  std::unique_ptr<xenithium::server::Server> srv;
  std::thread th;
  std::string base;
  ~Running() {
    if (srv) srv->stop();
    if (th.joinable()) th.join();
  }
};

void start_server(Running &r, ScriptEngine &e, const xenithium::text::Tokenizer &tok, int idle_touch_ms, bool wsl) {
  xenithium::server::Config cfg;
  cfg.host = "127.0.0.1";
  cfg.port = 0;
  cfg.sse_keepalive_ms = 0;
  cfg.idle_touch_ms = idle_touch_ms;
  cfg.wsl = wsl;
  r.srv = std::make_unique<xenithium::server::Server>(cfg, e, tok, nullptr);
  std::string err;
  if (!r.srv->listen(err)) {
    std::fprintf(stderr, "listen: %s\n", err.c_str());
    std::exit(1);
  }
  e.start(r.srv->sink());
  r.base = "http://127.0.0.1:" + std::to_string(r.srv->port());
  r.th = std::thread([&r] { r.srv->run(); });
}

// a metric's value from /metrics (-1 = not listed)
double metric(const std::string &base, const std::string &name) {
  const auto res = xenithium::http::request("GET", base + "/metrics", "", 10);
  const size_t at = res.body.find("\n" + name + "{");
  if (at == std::string::npos) return -1;
  const size_t sp = res.body.find("} ", at);
  return sp == std::string::npos ? -1 : std::atof(res.body.c_str() + sp + 2);
}

bool wait_for(const std::function<bool()> &f, int ms) {
  const auto end = std::chrono::steady_clock::now() + std::chrono::milliseconds(ms);
  while (std::chrono::steady_clock::now() < end) {
    if (f()) return true;
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
  }
  return f();
}

void test_keepalive(const std::string &tokdir) {
  std::fprintf(stderr, "idle keep-alive\n");
  xenithium::text::Tokenizer tok;
  std::string err;
  if (!tok.load(tokdir, err)) {
    expect(false, "load the byte tokenizer: " + err);
    return;
  }
  {  // off (the default outside WSL2): nothing is ever sent, no keep-alive metrics
    ScriptEngine e;
    Running r;
    start_server(r, e, tok, 0, false);
    std::this_thread::sleep_for(std::chrono::milliseconds(1300));
    expect(e.touches().empty(), "idle_touch_ms 0: the server sends nothing of its own while idle");
    expect(metric(r.base, "xenithium:idle_keepalive_total") < 0, "idle_touch_ms 0: no keep-alive metrics");
    expect(metric(r.base, "xenithium:garbage_replies_total") == 0, "the garbage-reply counter is always listed (0)");
  }
  {  // on: greedy 1-token requests of a fixed prompt, never while a request runs
    ScriptEngine e;
    e.step_ms = 25;  // a 64-token request runs ~200 ms
    e.touch_answers = {'A'};
    Running r;
    start_server(r, e, tok, 150, true);
    expect(wait_for([&] { return e.touches().size() >= 2; }, 3000), "idle_touch_ms 150: keep-alive requests sent while idle");
    const auto t = e.touches();
    bool shape = !t.empty();
    for (const auto &s : t)
      shape = shape && s.sp.max_tokens == 1 && s.sp.temperature == 0.0f && s.sp.ignore_eos && s.prompt == tok.encode("The capital of France is");
    expect(shape, "each keep-alive: max_tokens 1, greedy, ignore_eos, the fixed prompt \"The capital of France is\"");
    // a client request: no keep-alive while it runs
    int status = 0;
    std::thread client([&] {
      const auto res = xenithium::http::request("POST", r.base + "/v1/completions", "{\"prompt\":\"hi\",\"max_tokens\":64}", 30);
      status = res.status;
    });
    client.join();
    expect(status == 200, "a client request is answered while the keep-alive is on (" + std::to_string(status) + ")");
    std::this_thread::sleep_for(std::chrono::milliseconds(600));
    bool during = false;
    {
      std::lock_guard<std::mutex> lk(e.mu);
      for (const auto &s : e.subs) {
        if (s.sp.max_tokens != 1) continue;
        for (const auto &b : e.busy)
          if (s.at > b.first && s.at < b.second) during = true;
      }
    }
    expect(!during, "no keep-alive request is sent while a client request runs");
    expect(wait_for([&] { return metric(r.base, "xenithium:idle_keepalive_total") >= 2; }, 2000), "/metrics counts the keep-alive requests");
    expect(metric(r.base, "xenithium:idle_keepalive_mismatches_total") == 0, "the same answer every time: 0 mismatches");
  }
  {  // the answer changes (memory came back wrong): counted, warned
    ScriptEngine e;
    e.touch_answers = {'A', 'A', '!'};
    Running r;
    start_server(r, e, tok, 100, true);
    expect(wait_for([&] { return metric(r.base, "xenithium:idle_keepalive_mismatches_total") >= 1; }, 4000),
           "a keep-alive answer that differs from the first is counted (and logged as a WARNING)");
  }
  {  // the garbage-reply guard
    ScriptEngine e;
    Running r;
    start_server(r, e, tok, 0, true);
    e.reply = '!';
    auto res = xenithium::http::request("POST", r.base + "/v1/completions", "{\"prompt\":\"hi\",\"max_tokens\":40}", 30);
    expect(res.status == 200 && metric(r.base, "xenithium:garbage_replies_total") == 1, "a reply of 40 x '!' is counted as garbage (once)");
    e.reply = 'a';
    res = xenithium::http::request("POST", r.base + "/v1/completions", "{\"prompt\":\"hi\",\"max_tokens\":40}", 30);
    expect(res.status == 200 && metric(r.base, "xenithium:garbage_replies_total") == 1, "40 x 'a' (not punctuation): not counted");
    e.reply = '?';
    res = xenithium::http::request("POST", r.base + "/v1/completions", "{\"prompt\":\"hi\",\"max_tokens\":16}", 30);
    expect(res.status == 200 && metric(r.base, "xenithium:garbage_replies_total") == 1, "16 x '?' (under 32 in a row): not counted");
  }
}

}  // namespace

int main() {
  test_detection();
  test_estimate();
  test_options();
  const std::string dir = write_tokenizer_dir();
  test_keepalive(dir);
  fs::remove_all(dir);
  if (failures) {
    std::fprintf(stderr, "wsl-host: %d FAILED\n", failures);
    return 1;
  }
  std::fprintf(stderr, "wsl-host: all passed\n");
  return 0;
}
