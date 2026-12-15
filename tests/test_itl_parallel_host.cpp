// Host-only gate for c636: the ITL histogram counts every inter-token gap exactly once under parallel sampling.
//
// BatchEngine::spec_step() samples the rows of the step's sequences on parallel() worker threads; each request's
// inter-token gap is recorded by its worker in a per-request slot of a local vector (emit(..., &itl_s[k])) and the
// engine thread merges the slots into itl_add_ after parallel(...) returns (batch_engine.cpp, the itl_s merge right
// after the loop). Before the fix every worker called itl_add_.observe() on the shared histogram with no lock, and
// M3's /metrics showed vllm:inter_token_latency_seconds_bucket{le="+Inf"} 5,091 above ..._count (lost ++count races).
//
// This gate drives the real BatchEngine over a scripted StepModel with a drafter (draft_depth > 0, drafts are the
// model's own picks, so a greedy request accepts all of them): four requests run at once on four slots, so a
// speculative step carries more than one sequence and parallel(...) fans the rows out over the sampling pool
// (BatchConfig::sample_threads = 4 -> pool_ exists; parallel(n, fn) with n > 1 uses it). It then checks:
//   every request finished on length with its full token count (the speculative path emitted correctly);
//   the step really carried more than one sequence (the parallel path ran, not the n == 1 inline branch);
//   Stats::spec_drafts > 0 (speculative decoding actually ran);
//   Stats::itl.count > 0 and the sum of every ItlHistogram bucket == itl.count: one observation, one bucket, no
//   lost and no doubled ++count (the exact race M3's bucket-vs-count gap showed).
// No GPU, no checkpoint, no network: everything runs on a scripted model in memory.
// Copyright 2026 nxtlvltech. Added for an unofficial Qwen4-35B-A3B / Arc Pro B70 port of Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#include <algorithm>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <map>
#include <mutex>
#include <string>
#include <vector>

#include "xenithium/core/batch_engine.hpp"

namespace core = xenithium::core;

namespace {

int g_failures = 0;
void expect(bool ok, const std::string &what) {
  std::printf("[%s] %s\n", ok ? "PASS" : "FAIL", what.c_str());
  if (!ok) ++g_failures;
}

// The scripted model's ids: 0 is the EOS (never emitted), the outputs are 10..49, the prompts use 20..49.
constexpr int32_t kEos = 0;
constexpr int kVocab = 64;

// A StepModel with no numbers in it: every pick is a function of the slot's history length alone, and the drafts are
// the model's own next picks, so a greedy request accepts all of them (the verify/accept/drafts plumbing is the
// thinking-budget gate's, chains only).
class DraftModel final : public core::StepModel {
 public:
  DraftModel(int slots, int64_t cap) : hist_(static_cast<size_t>(slots)), plen_(static_cast<size_t>(slots), 0), cap_(cap) {}

  int slots() const override { return static_cast<int>(hist_.size()); }
  int64_t capacity() const override { return cap_; }
  int64_t vocab() const override { return kVocab; }
  int max_rows() const override { return 16; }
  int prefill_chunk() const override { return 512; }

  // The script's token after `len` tokens of a prompt of `plen`: never the EOS, so every request runs to max_tokens.
  int32_t pick_after(int plen, size_t len) const {
    const int out = static_cast<int>(len) - plen;
    (void)out;
    return static_cast<int32_t>(10 + len % 40);
  }
  int32_t pick_of(int s) const { return pick_after(plen_[static_cast<size_t>(s)], hist_.at(static_cast<size_t>(s)).size()); }

  void begin(int s) override {
    hist_.at(static_cast<size_t>(s)).clear();
    plen_.at(static_cast<size_t>(s)) = 0;
  }
  void prefill(int s, const int32_t *t, int n, int32_t next) override {
    (void)next;
    auto &h = hist_.at(static_cast<size_t>(s));
    h.insert(h.end(), t, t + n);
    plen_.at(static_cast<size_t>(s)) = static_cast<int>(h.size());
    pf_slot_ = s;
  }
  int32_t prefill_pick() override { return pick_of(pf_slot_); }
  void prefill_logits(std::vector<float> &row) override {
    row.assign(static_cast<size_t>(kVocab), 0.0f);
    row[static_cast<size_t>(prefill_pick())] = 8.0f;
  }

  void step(const std::vector<int> &sl, const int32_t *t) override {
    picks_.clear();
    max_seqs_ = std::max(max_seqs_, static_cast<int>(sl.size()));
    for (size_t i = 0; i < sl.size(); ++i) {
      auto &h = hist_.at(static_cast<size_t>(sl[i]));
      h.push_back(t[i]);
      if (static_cast<int64_t>(h.size()) > cap_) ++errors_;
      picks_.push_back(pick_of(static_cast<int>(sl[i])));
    }
  }
  void picks(int rows, int32_t *out) override {
    for (int i = 0; i < rows; ++i) out[static_cast<size_t>(i)] = picks_.at(static_cast<size_t>(i));
  }
  void logits(int rows, std::vector<float> &out) override {
    out.assign(static_cast<size_t>(rows) * static_cast<size_t>(kVocab), 0.0f);
    for (int i = 0; i < rows; ++i)
      out[static_cast<size_t>(i) * static_cast<size_t>(kVocab) + static_cast<size_t>(picks_.at(static_cast<size_t>(i)))] = 8.0f;
  }

  // ---- speculative drafts: the model's own picks, so a greedy request accepts all of them ----
  int draft_depth(int n) const override {
    const int d = max_rows() / std::max(1, n) - 1;
    return d <= 0 ? 0 : std::min(3, d);
  }
  std::vector<int32_t> drafts_from(int s, int32_t last, int d) const {
    std::vector<int32_t> out;
    auto ht = hist_.at(static_cast<size_t>(s));
    ht.push_back(last);
    for (int i = 0; i < d; ++i) {
      const int32_t p = pick_after(plen_[static_cast<size_t>(s)], ht.size());
      out.push_back(p);
      ht.push_back(p);
    }
    return out;
  }
  std::vector<int32_t> first_drafts(int s, int32_t first, int d, int sequences) override {
    (void)sequences;
    return drafts_from(s, first, d);
  }
  void verify(const std::vector<core::StepModel::SpecSeg> &segs) override {
    picks_.clear();
    pending_.clear();
    max_seqs_ = std::max(max_seqs_, static_cast<int>(segs.size()));
    for (const auto &g : segs) {
      if (g.rows < 1 || g.parent) ++errors_;  // this gate drafts chains only
      auto ht = hist_.at(static_cast<size_t>(g.slot));
      for (int k = 0; k < g.rows; ++k) {
        ht.push_back(g.tokens[k]);
        picks_.push_back(pick_after(plen_[static_cast<size_t>(g.slot)], ht.size()));
      }
      pending_.push_back({g.slot, std::vector<int32_t>(g.tokens, g.tokens + g.rows)});
    }
  }
  std::vector<std::vector<int32_t>> accept(const std::vector<core::StepModel::SpecAccept> &a) override {
    std::vector<std::vector<int32_t>> out;
    if (a.size() != pending_.size()) ++errors_;
    for (size_t k = 0; k < a.size() && k < pending_.size(); ++k) {
      const int s = pending_[k].first;
      const std::vector<int32_t> &toks = pending_[k].second;
      const int n = a[k].n;
      if (n < 1 || n > static_cast<int>(toks.size())) ++errors_;
      auto &h = hist_.at(static_cast<size_t>(s));
      for (int r = 0; r < n && r < static_cast<int>(toks.size()); ++r) {
        h.push_back(toks[static_cast<size_t>(r)]);
        if (static_cast<int64_t>(h.size()) > cap_) ++errors_;
      }
      out.push_back(a[k].depth > 0 ? drafts_from(s, a[k].next[std::min(n, static_cast<int>(toks.size())) - 1], a[k].depth)
                                   : std::vector<int32_t>{});
    }
    return out;
  }

  int max_seqs_ = 0;  // the most sequences one step/verify carried: the parallel path's width
  int errors_ = 0;

 private:
  std::vector<std::vector<int32_t>> hist_;
  std::vector<int> plen_;
  int64_t cap_;
  int pf_slot_ = 0;
  std::vector<int32_t> picks_;
  std::vector<std::pair<int, std::vector<int32_t>>> pending_;
};

struct Got {
  std::vector<int32_t> toks;
  core::Finish fin = core::Finish::none;
  std::string error;
};

struct Collect final : core::EventSink {
  std::mutex mu;
  std::condition_variable cv;
  std::map<uint64_t, Got> by;
  void on_events(const core::Event *e, size_t n) override {
    std::lock_guard<std::mutex> lk(mu);
    for (size_t i = 0; i < n; ++i) {
      Got &g = by[e[i].id];
      g.toks.insert(g.toks.end(), e[i].tokens, e[i].tokens + e[i].n);
      if (e[i].finish != core::Finish::none) {
        g.fin = e[i].finish;
        g.error = e[i].error;
      }
    }
    cv.notify_all();
  }
  bool wait_all(const std::vector<uint64_t> &ids, double s = 60) {
    std::unique_lock<std::mutex> lk(mu);
    return cv.wait_for(lk, std::chrono::duration<double>(s), [&] {
      for (uint64_t id : ids)
        if (by[id].fin == core::Finish::none) return false;
      return true;
    });
  }
};

std::vector<int32_t> prompt_of(int len) {
  std::vector<int32_t> p(static_cast<size_t>(len));
  for (int k = 0; k < len; ++k) p[static_cast<size_t>(k)] = 20 + (k * 7) % 30;
  return p;
}

core::SamplingParams greedy(int max_tokens) {
  core::SamplingParams p;
  p.temperature = 0.0f;
  p.max_tokens = max_tokens;
  return p;
}

// Four requests at once on four slots, every decode step speculative (the model's own drafts), sampling fanned out
// over sample_threads = 4 host threads. The ITL histogram must count every gap exactly once.
void test_itl_counted_once_under_parallel_spec_decode() {
  constexpr int kReqs = 4, kMaxTokens = 40;
  DraftModel fm(kReqs, 4096);
  core::BatchConfig bc;
  bc.eos_ids = {kEos};
  bc.log_interval_s = 0;
  bc.adaptive_depth = false;
  bc.sample_threads = 4;  // > 1: the engine builds its sampling pool (batch_engine.cpp: `if (cfg_.sample_threads > 1) pool_ = ...`)
  core::BatchEngine e(fm, bc);
  Collect sink;
  e.start(&sink);
  std::vector<uint64_t> ids;
  for (uint64_t id = 1; id <= kReqs; ++id) {
    e.submit(id, prompt_of(30 + static_cast<int>(id) * 5), greedy(kMaxTokens));
    ids.push_back(id);
  }
  const bool done = sink.wait_all(ids);
  expect(done, "all four concurrent requests got a final answer");
  int ok = 0;
  for (uint64_t id : ids)
    ok += sink.by[id].fin == core::Finish::length && sink.by[id].toks.size() == static_cast<size_t>(kMaxTokens);
  expect(ok == kReqs, "every request ran to its " + std::to_string(kMaxTokens) + " tokens on length (" + std::to_string(ok) + "/" + std::to_string(kReqs) + ")");
  expect(fm.errors_ == 0, "the scripted model saw no bad verify/accept shape");
  expect(fm.max_seqs_ >= 2, "a step carried more than one sequence (" + std::to_string(fm.max_seqs_) +
                                "): the parallel sampling path ran, not its n == 1 inline branch");
  e.stop();
  const core::Stats st = e.stats();
  expect(st.spec_drafts > 0, "speculative decoding ran (Stats::spec_drafts = " + std::to_string(st.spec_drafts) + ")");
  uint64_t total = 0;
  for (int i = 0; i <= core::ItlHistogram::kBounds; ++i) total += st.itl.bucket[i];
  expect(st.itl.count > 0, "the ITL histogram has samples (count = " + std::to_string(st.itl.count) + ")");
  expect(total == st.itl.count, "every ITL observation landed in exactly one bucket: sum of all " +
                                   std::to_string(core::ItlHistogram::kBounds + 1) + " buckets (" + std::to_string(total) +
                                   ") == itl.count (" + std::to_string(st.itl.count) + ")");
  expect(st.itl.count >= static_cast<uint64_t>(kReqs), "at least one ITL sample per request (" + std::to_string(st.itl.count) +
                                                          " >= " + std::to_string(kReqs) + ")");
  std::printf("     [info] steps = %llu, generation_tokens = %llu, spec_drafts = %llu, spec_accepted_tokens = %llu, "
              "itl.count = %llu, sum(bucket) = %llu, max_seqs_per_step = %d\n",
              static_cast<unsigned long long>(st.steps), static_cast<unsigned long long>(st.generation_tokens),
              static_cast<unsigned long long>(st.spec_drafts), static_cast<unsigned long long>(st.spec_accepted_tokens),
              static_cast<unsigned long long>(st.itl.count), static_cast<unsigned long long>(total), fm.max_seqs_);
}

}  // namespace

int main() {
  std::printf("== itl-parallel gate (c636: ITL counted once under parallel spec decode) ==\n");
  try {
    test_itl_counted_once_under_parallel_spec_decode();
  } catch (const std::exception &x) {
    std::printf("[FAIL] exception: %s\n", x.what());
    ++g_failures;
  }
  if (g_failures) {
    std::printf("FAILED: %d failure(s)\n", g_failures);
    return 1;
  }
  std::printf("OK: 0 failure(s)\n");
  return 0;
}