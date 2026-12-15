// How a chat request's reasoning fields become the template's options, shared by the server and the offline
// token-comparison tool (xenithium-render-tokens) so both run exactly the same code.
//   * top-level enable_thinking (bool) has the same meaning as chat_template_kwargs.enable_thinking; an explicit
//     chat_template_kwargs.enable_thinking wins over the top-level field;
//   * request-level reasoning_effort overrides chat_template_kwargs.reasoning_effort unless null / "auto";
//   * {"reasoning":{"effort":X}} (OpenRouter style) stands in for it when it is not set;
//   * a top-level effort also sets enable_thinking = (effort != "none") when the request did not pass enable_thinking;
//   * an effort of none/off/false/0/disabled (any case) switches thinking off and "off wins" over enable_thinking=true,
//     so the output parser and the budget follow it.
// Copyright 2026 nxtlvltech. Added for an unofficial Qwen4-35B-A3B / Arc Pro B70 port of Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#pragma once
#include "xenithium/server/thinking_budget.hpp"
#include "xenithium/text/chat.hpp"
#include "xenithium/util/json.hpp"

namespace xenithium::server {

// Fills opt.reasoning_effort (alias_storage keeps an aliased value alive); returns the effective enable_thinking value
// (nullptr = unset). The caller sets opt.enable_thinking = text::flag_of(result).
// default_thinking (--default-thinking, "" = the template decides): what a request that does not ask gets, either "off"
// or an effort ("low", "high", "xhigh"); the request's own enable_thinking / reasoning effort wins.
inline const json::Value *chat_reasoning_options(const json::Value &r, const json::Value *kw, text::ChatOptions &opt,
                                                 json::Value &alias_storage, const std::string &default_thinking = {}) {
  using json::Value;
  static const Value kTrue = Value::boolean(true), kFalse = Value::boolean(false);
  const Value *et = kw ? kw->get("enable_thinking") : nullptr;
  if (!et) {
    if (const Value *top_et = r.get("enable_thinking"); top_et && top_et->is_bool()) et = top_et;
  }
  opt.reasoning_effort = kw ? kw->get("reasoning_effort") : nullptr;
  const Value *top = r.get("reasoning_effort");
  if (!top || top->is_null() || (top->is_string() && top->str == "auto")) {
    top = nullptr;
    bool aliased = false;
    const std::string ae = request_effort(r, &aliased);
    if (aliased) {
      alias_storage = Value::string(ae);
      top = &alias_storage;
    }
  }
  if (top) {
    opt.reasoning_effort = top;
    if (!et) et = (top->is_string() && top->str == "none") ? &kFalse : &kTrue;
  }
  if (opt.reasoning_effort && !opt.reasoning_effort->is_null()) {
    const Value *ev = opt.reasoning_effort;
    // the JSON false is off too (like 0): reasoning_effort:false + no enable_thinking was a 400 on Qwen4
    const bool off = ev->is_string() ? thinking_effort_off(thinking_lower_trim(ev->str))
                                     : ((ev->is_number() && ev->num == 0) || (ev->is_bool() && !ev->b));
    if (off) et = &kFalse;
  }
  if (default_thinking == "off") {
    if (!et) et = &kFalse;
  } else if ((default_thinking == "low" || default_thinking == "high" || default_thinking == "xhigh") &&
             (!opt.reasoning_effort || opt.reasoning_effort->is_null())) {
    static const Value kLow = Value::string("low"), kHigh = Value::string("high"), kXhigh = Value::string("xhigh");
    opt.reasoning_effort = default_thinking == "low" ? &kLow : default_thinking == "high" ? &kHigh : &kXhigh;
    if (!et) et = &kTrue;
  }
  return et;
}

}  // namespace xenithium::server
