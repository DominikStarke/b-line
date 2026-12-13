// The launcher's chat with the served model: the conversation state, the worker that streams an
// answer over the OpenAI endpoint, and cancel. The tab itself (drawing, keys) lives in app.cpp.
// Semantics: a send appends the user turn and an empty assistant turn, then a worker POSTs
// /v1/chat/completions with stream: true and folds the content/reasoning deltas into the assistant
// turn. History = every finished turn, re-sent on each request. A cancelled or failed answer is
// dropped from the history (it is truncated, not an answer); the user turn stays, so the next
// send continues the conversation without the garbage. A send may name a served model (the "model"
// field of the request) and an API key (read_api_key_file's result): the key then rides an
// "Authorization: Bearer" header, the same scheme the server's --api-key-file checks. The key is
// never printed, logged or shown: it only ever goes into that header, and no error text carries it.
#pragma once

#include <atomic>
#include <chrono>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace xenithium::launch {

// The API key file's content: the file's bytes with a leading UTF-8 BOM and leading / trailing
// whitespace (\r, \n, space, tab) stripped - exactly how the server reads its own --api-key-file
// (tools/server/main.cpp), so a launcher and a server pointed at the same file agree on the key.
// A key file that holds more than one line gives its first line only (everything from the first \r
// or \n on is dropped): the key rides "Authorization: Bearer <key>", so a line break inside it
// would end that header and inject another one.
// "" when the file is missing, unreadable, or holds nothing but whitespace. Never log or print the
// result: it is a secret and only ever rides the Authorization header.
std::string read_api_key_file(const std::string &path);

class ChatSession {
 public:
  using Clock = std::chrono::steady_clock;

  struct Msg {
    std::string role;  // "user" or "assistant"
    std::string reasoning;  // assistant only: the thinking deltas
    std::string text;  // the content
    bool done = false;  // assistant only: the answer finished
  };
  enum class Status : uint8_t { idle, running, done, error, cancelled };

  struct State {
    std::vector<Msg> msgs;
    Status status = Status::idle;
    std::string error;  // status == error: what went wrong
    Clock::time_point started{};  // the running / last request (elapsed = now - started while running)
    double elapsed = 0;  // seconds of the last finished request
    long long tokens = -1;  // completion tokens of the last answer (usage chunk); -1 unknown
  };

  ChatSession();
  ~ChatSession();
  ChatSession(const ChatSession &) = delete;
  ChatSession &operator=(const ChatSession &) = delete;

  State get() const;
  bool busy() const;  // a request is streaming
  // false when one is still running. api_key: sent as "Authorization: Bearer" when non-empty
  // (read_api_key_file's result); model: the served model name, set as the request's "model" field
  // when non-empty. Neither is ever shown or logged.
  bool send(const std::string &text, int port, const std::string &api_key = "", const std::string &model = "");
  void cancel();  // aborts the stream (the socket closes; the server sees it)
  void clear();  // drops the conversation (refused while busy)

 private:
  void run(std::string body, int port, std::string api_key);  // the worker: connect, POST, parse the SSE

  mutable std::mutex mu_;
  std::vector<Msg> msgs_;
  Status status_ = Status::idle;
  std::string error_;
  Clock::time_point started_{};
  double elapsed_ = 0;
  long long tokens_ = -1;
  std::thread th_;
  std::atomic<bool> cancel_{false};
  std::atomic<int> fd_{-1};  // the request socket, so cancel can unblock the recv
};

}  // namespace xenithium:launch
