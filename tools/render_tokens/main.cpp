// xenithium-render-tokens: the prompt a chat request becomes in the server, offline. Host only: no GPU, no model
// weights - the checkpoint directory is read for config.json + tokenizer.json only.
// xenithium-render-tokens --model DIR --template FILE --cases FILE --out FILE [--images] [--effort-raise] [--default-thinking V] [--flat]
// ids are built span by span when the format fills spans (Qwen4: Tokenizer::encode_spans, as the server does);
// --flat = the old whole-string Tokenizer::encode; --effort-raise = the server's --effort-raise 1;
// --default-thinking = the server's --default-thinking (off, low, high or xhigh).
// cases: a JSON array of {"name", "request": {the /v1/chat/completions body}}. out: a JSON array of
// {"name", "ok", "err", "text", "ids", "thinking"} where text is the rendered prompt string and ids its token ids, built by
// the very code the server runs (chat_reasoning_options -> ChatFormat::render -> Tokenizer::encode). Image parts stay one
// placeholder token (the server expands it to the image's own token count afterwards).
// Exit: 0 written, 2 usage / I/O error.
// Copyright 2026 nxtlvltech. Added for an unofficial Qwen4-35B-A3B / Arc Pro B70 port of Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#include <cstdio>
#include <fstream>
#include <sstream>
#include <string>

#include "xenithium/model/arch.hpp"
#include "xenithium/model/config.hpp"
#include "xenithium/server/chat_request.hpp"
#include "xenithium/text/chat.hpp"
#include "xenithium/text/tokenizer.hpp"
#include "xenithium/util/json.hpp"

namespace json = xenithium::json;
namespace text = xenithium::text;

static bool read_file(const std::string &p, std::string &s) {
  std::ifstream f(p, std::ios::binary);
  if (!f) return false;
  std::ostringstream ss;
  ss << f.rdbuf();
  s = ss.str();
  return true;
}

int main(int argc, char **argv) {
  std::string model, tmpl = "auto", cases, out, default_thinking;
  bool images = true, effort_raise = false, flat = false;
  for (int i = 1; i < argc; ++i) {
    const std::string a = argv[i];
    auto val = [&]() -> std::string {
      if (i + 1 >= argc) std::exit(2);
      return argv[++i];
    };
    if (a == "--model") model = val();
    else if (a == "--template") tmpl = val();
    else if (a == "--cases") cases = val();
    else if (a == "--out") out = val();
    else if (a == "--no-images") images = false;
    else if (a == "--images") images = true;
    else if (a == "--effort-raise") effort_raise = true;
    else if (a == "--default-thinking") {
      default_thinking = val();
      if (default_thinking == "on") default_thinking.clear();
    }
    else if (a == "--flat") flat = true;
    else {
      std::fprintf(stderr, "usage: xenithium-render-tokens --model DIR --template FILE --cases FILE --out FILE [--no-images] [--effort-raise] [--default-thinking V] [--flat]\n");
      return 2;
    }
  }
  if (model.empty() || cases.empty() || out.empty()) return std::fprintf(stderr, "missing --model/--cases/--out\n"), 2;
  try {
    const auto mcfg = xenithium::model::ModelConfig::load(model);
    const auto arch = xenithium::model::open_arch(mcfg);
    std::string note;
    auto fmt = text::open_chat_format(arch->id(), model, tmpl, &note);
    if (!fmt) return std::fprintf(stderr, "chat format: %s\n", note.c_str()), 2;
    std::fprintf(stderr, "render-tokens: arch %s, %s\n", std::string(arch->id()).c_str(), note.c_str());
    text::Tokenizer tok;
    std::string err;
    if (!tok.load(model, err)) return std::fprintf(stderr, "tokenizer: %s\n", err.c_str()), 2;
    std::string src;
    json::Value in;
    if (!read_file(cases, src) || !json::parse(src, in, &err) || !in.is_array()) return std::fprintf(stderr, "cases: %s\n", err.c_str()), 2;
    json::Value res = json::Value::array();
    for (const auto &c : in.arr) {
      json::Value o = json::Value::object();
      const std::string *name = c.get_string("name");
      o.set("name", json::Value::string(name ? *name : ""));
      const json::Value *r = c.get("request");
      const json::Value *messages = r ? r->get("messages") : nullptr;
      if (!messages) { o.set("ok", json::Value::boolean(false)); o.set("err", json::Value::string("no messages")); res.arr.push_back(o); continue; }
      text::ChatOptions opt;
      const json::Value *kw = r->get_object("chat_template_kwargs");
      json::Value alias;
      const json::Value *et = xenithium::server::chat_reasoning_options(*r, kw, opt, alias, default_thinking);
      opt.enable_thinking = text::flag_of(et);
      opt.preserve_thinking = text::flag_of(kw ? kw->get("preserve_thinking") : nullptr);
      opt.kwargs = kw;
      opt.images = images;
      opt.effort_raise = effort_raise;
      std::vector<xenithium::text::TextSpan> spans;
      if (!flat) opt.spans = &spans;
      const json::Value *tools = r->get("tools");
      if (tools && (!tools->is_array() || tools->arr.empty())) tools = nullptr;
      std::string rendered, rerr;
      const bool ok = fmt->render(*messages, tools, opt, rendered, rerr);
      o.set("ok", json::Value::boolean(ok));
      o.set("thinking", json::Value::boolean(fmt->thinking(et)));
      if (ok) {
        o.set("text", json::Value::string(rendered));
        json::Value ids = json::Value::array();
        for (int32_t t : tok.encode_spans(rendered, spans)) ids.arr.push_back(json::Value::integer(t));
        o.set("ids", ids);
        o.set("spans", json::Value::integer(static_cast<long long>(spans.size())));
      } else {
        o.set("err", json::Value::string(rerr));
      }
      res.arr.push_back(o);
    }
    std::string s;
    json::write(res, s);
    std::ofstream f(out, std::ios::binary);
    f << s << "\n";
  } catch (const std::exception &e) {
    std::fprintf(stderr, "render-tokens: %s\n", e.what());
    return 2;
  }
  return 0;
}
