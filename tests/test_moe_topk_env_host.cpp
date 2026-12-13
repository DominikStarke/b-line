// Host-only gate for the opt-in test-time MoE top-k on the server's command line and environment (c587): --moe-topk /
// XEN_MOE_TOPK and --moe-topk-norm / XEN_MOE_TOPK_NORM. Defaults stay 0 / none (the checkpoint's top-k, the stock route); the flag
// wins over the environment (also an explicit 0 / none); out-of-range or unknown values and token_alpha without an expert count
// exit 2. Bounds against the checkpoint (k_train, expert count) are checked at model load (test-moe-topk-host: Config).
#include <cstdio>
#include <cstdlib>
#include <string>
#include <vector>

#include "../tools/server/options.hpp"
#include "xenithium/serve/options.hpp"

namespace {
int g_failures = 0;
void expect(bool ok, const std::string &what) {
  std::printf("[%s] %s\n", ok ? "PASS" : "FAIL", what.c_str());
  if (!ok) ++g_failures;
}
int parse_line(const std::vector<const char *> &args, xenithium::serve::Options &o) {
  std::vector<char *> argv;
  for (const char *a : args) argv.push_back(const_cast<char *>(a));
  return xenithium::server_cli::parse(static_cast<int>(argv.size()), argv.data(), o);
}
int run(const std::vector<const char *> &extra, xenithium::serve::Options &o) {
  std::vector<const char *> a = {"xenithium-server", "--model", "/tmp"};
  a.insert(a.end(), extra.begin(), extra.end());
  return parse_line(a, o);
}
}  // namespace

int main() {
  unsetenv("XEN_MOE_TOPK");
  unsetenv("XEN_MOE_TOPK_NORM");
  { xenithium::serve::Options o; expect(run({}, o) == -1 && o.moe_topk == 0 && o.moe_topk_norm.empty(), "defaults: 0 (the checkpoint's) and no calibration"); }
  { xenithium::serve::Options o; expect(run({"--moe-topk", "16", "--moe-topk-norm", "token_alpha"}, o) == -1 && o.moe_topk == 16 && o.moe_topk_norm == "token_alpha", "flags: 16 + token_alpha"); }
  { xenithium::serve::Options o; expect(run({"--moe-topk", "4"}, o) == -1 && o.moe_topk == 4 && o.moe_topk_norm.empty(), "flag: 4 plain"); }
  { xenithium::serve::Options o; expect(run({"--moe-topk", "1"}, o) == -1 && o.moe_topk == 1, "flag: 1 (lowest)"); }
  { xenithium::serve::Options o; expect(run({"--moe-topk", "0"}, o) == -1 && o.moe_topk == 0, "flag: 0 = the checkpoint's"); }
  { xenithium::serve::Options o; expect(run({"--moe-topk", "17"}, o) == 2, "flag: 17 exits 2 (16 lanes)"); }
  { xenithium::serve::Options o; expect(run({"--moe-topk", "-1"}, o) == 2, "flag: -1 exits 2"); }
  { xenithium::serve::Options o; expect(run({"--moe-topk", "x"}, o) == 2, "flag: x exits 2"); }
  { xenithium::serve::Options o; expect(run({"--moe-topk", "8", "--moe-topk-norm", "global_alpha"}, o) == 2, "flag: an unknown norm exits 2"); }
  { xenithium::serve::Options o; expect(run({"--moe-topk-norm", "token_alpha"}, o) == 2, "flag: token_alpha without --moe-topk exits 2"); }
  { xenithium::serve::Options o; expect(run({"--moe-topk", "8", "--moe-topk-norm", "none"}, o) == -1 && o.moe_topk_norm == "none", "flag: none is accepted"); }
  setenv("XEN_MOE_TOPK", "16", 1);
  setenv("XEN_MOE_TOPK_NORM", "token_alpha", 1);
  { xenithium::serve::Options o; expect(run({}, o) == -1 && o.moe_topk == 16 && o.moe_topk_norm == "token_alpha", "env: XEN_MOE_TOPK=16 XEN_MOE_TOPK_NORM=token_alpha"); }
  { xenithium::serve::Options o; expect(run({"--moe-topk", "4"}, o) == -1 && o.moe_topk == 4 && o.moe_topk_norm == "token_alpha", "the flag wins over XEN_MOE_TOPK (the norm still from env)"); }
  { xenithium::serve::Options o; expect(run({"--moe-topk", "0", "--moe-topk-norm", "none"}, o) == -1 && o.moe_topk == 0 && o.moe_topk_norm == "none", "explicit 0 / none win over the environment"); }
  setenv("XEN_MOE_TOPK", "", 1);
  setenv("XEN_MOE_TOPK_NORM", "", 1);
  { xenithium::serve::Options o; expect(run({}, o) == -1 && o.moe_topk == 0 && o.moe_topk_norm.empty(), "env: empty = off"); }
  setenv("XEN_MOE_TOPK", "99", 1);
  { xenithium::serve::Options o; expect(run({}, o) == 2, "env: XEN_MOE_TOPK=99 exits 2"); }
  setenv("XEN_MOE_TOPK", "many", 1);
  { xenithium::serve::Options o; expect(run({}, o) == 2, "env: XEN_MOE_TOPK=many exits 2"); }
  unsetenv("XEN_MOE_TOPK");
  setenv("XEN_MOE_TOPK_NORM", "token_alpha", 1);
  { xenithium::serve::Options o; expect(run({}, o) == 2, "env: token_alpha without a count exits 2"); }
  setenv("XEN_MOE_TOPK_NORM", "bogus", 1);
  { xenithium::serve::Options o; expect(run({"--moe-topk", "8"}, o) == 2, "env: an unknown norm exits 2"); }
  unsetenv("XEN_MOE_TOPK_NORM");

  std::printf("%s (%d failures)\n", g_failures ? "FAIL" : "PASS", g_failures);
  return g_failures ? 1 : 0;
}
