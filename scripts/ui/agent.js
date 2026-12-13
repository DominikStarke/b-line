/* SPDX-License-Identifier: Apache-2.0
 * Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
 *
 * Opt-in B-Line Agent frontend module (served from GET /ui/assets/agent.js).
 *
 * Security invariants:
 *   * Zero external URLs, zero eval/Function, zero innerHTML/HTML sinks, zero inline on* handlers.
 *   * Zero localStorage or sessionStorage access: receives Bearer headers via host.getHeaders().
 *   * Never mutates agent config: GET /ui/api/agent/config is strictly read-only, and default mode
 *     is always "chat" (no tools). Modes "plan" (read-only) and "ask" (approve writes) appear only
 *     when the admin enabled agent.json on the server.
 *   * All model output, file paths, tool outputs, and unified diffs render via textContent only.
 */
(function (root) {
  "use strict";

  var END_AGENT_CONFIG = "/ui/api/agent/config";
  var END_AGENT_TURN = "/ui/api/agent/turn";
  var END_AGENT_APPROVE = "/ui/api/agent/approve";
  var END_AGENT_STOP = "/ui/api/agent/stop";

  var TOOL_TAGS = {
    list_dir: "LIST",
    read_file: "READ",
    grep_text: "GREP",
    find_files: "FIND",
    write_file: "WRITE",
    patch_file: "PATCH",
    web_fetch: "WEB",
    web_search: "SEARCH",
    load_skill: "SKILL"
  };

  function el(doc, tag, cls, text) {
    var n = doc.createElement(tag);
    if (cls) { n.className = cls; }
    if (text !== undefined && text !== null) { n.textContent = String(text); }
    return n;
  }

  function clearNode(node) {
    while (node && node.firstChild) { node.removeChild(node.firstChild); }
  }

  function setHidden(node, hidden) {
    if (!node) { return; }
    if (hidden) { node.setAttribute("hidden", ""); } else { node.removeAttribute("hidden"); }
  }

  /* c643 F20: the mode badge used to talk about workspace files whatever the deployment actually
     enabled. GET /ui/api/agent/config exposes the real tool set under `tools` (bline_agent_lib
     .public_config(), extended with bline_agent_web.public_capabilities() by the router), so the badge
     is built from that. Pure string building for textContent -- no HTML sink, no eval, no on*=.
     c649 N8.2b: MCP tools are Ask-only (read_only=False), so the Plan badge must never list MCP --
     "Read-only tools: ... MCP (cannot edit files)" would promise an editing path that does not exist. */
  function capabilityLabels(cfg, mode) {
    var tools = (cfg && cfg.tools && typeof cfg.tools === "object") ? cfg.tools : null;
    if (!tools) { return ""; }
    var out = [];
    if (Array.isArray(tools.workspace) && tools.workspace.length > 0) { out.push("workspace"); }
    var search = tools.web_search;
    var webOn = tools.web_fetch === true
      || (typeof search === "string" && search !== "" && search !== "off");
    if (webOn) { out.push("web"); }
    if (tools.skills === true) { out.push("skills"); }
    if (tools.mcp === true && mode !== "plan") { out.push("MCP"); }
    return out.join(", ");
  }

  function normalizeEol(text) {
    return String(text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
  }

  function sseDrain(buf, chunkText) {
    var out = [];
    var s = normalizeEol(buf + chunkText);
    var i;
    while ((i = s.indexOf("\n\n")) !== -1) {
      out.push(s.slice(0, i));
      s = s.slice(i + 2);
    }
    return { events: out, rest: s };
  }

  function sseDataOf(block) {
    var lines = String(block || "").split("\n");
    var data = [];
    var i, line, v;
    for (i = 0; i < lines.length; i += 1) {
      line = lines[i];
      if (line.charAt(line.length - 1) === "\r") { line = line.slice(0, -1); }
      if (line === "" || line.charAt(0) === ":") { continue; }
      if (line.indexOf("data:") === 0) {
        v = line.slice(5);
        if (v.charAt(0) === " ") { v = v.slice(1); }
        data.push(v);
      }
    }
    return data.join("\n");
  }

  function parseAgentEvent(payload) {
    if (!payload) { return null; }
    if (payload === "[DONE]") { return { type: "done" }; }
    try {
      var obj = JSON.parse(payload);
      return (obj && typeof obj === "object" && typeof obj.type === "string") ? obj : null;
    } catch (err) {
      return null;
    }
  }

  function toolTag(name) {
    var n = String(name || "");
    if (TOOL_TAGS[n]) { return TOOL_TAGS[n]; }
    if (n.indexOf("mcp__") === 0) { return "MCP"; }
    return "TOOL";
  }

  function formatToolSummary(name, args) {
    var a = (args && typeof args === "object") ? args : {};
    if (typeof a.path === "string" && a.path) {
      if (name === "grep_text" && typeof a.query === "string") {
        return a.query + " in " + a.path;
      }
      return a.path;
    }
    if (typeof a.query === "string" && a.query) { return a.query; }
    if (typeof a.pattern === "string" && a.pattern) { return a.pattern; }
    if (typeof a.skill === "string" && a.skill) { return a.skill; }
    return name || "tool";
  }

  function renderDiffLines(doc, diffText) {
    var pre = el(doc, "div", "ag-diff");
    pre.setAttribute("tabindex", "0");
    var lines = String(diffText || "(no diff)").split("\n");
    var i, ln, cls;
    for (i = 0; i < lines.length; i += 1) {
      ln = lines[i];
      cls = "ag-diff-ln";
      if (ln.indexOf("+++") === 0 || ln.indexOf("---") === 0) { cls += " hdr"; }
      else if (ln.indexOf("@@") === 0) { cls += " hunk"; }
      else if (ln.indexOf("+") === 0) { cls += " add"; }
      else if (ln.indexOf("-") === 0) { cls += " del"; }
      pre.appendChild(el(doc, "div", cls, ln));
    }
    return pre;
  }

  function renderToolCard(doc, ev) {
    var det = el(doc, "details", "ag-tool");
    var sum = el(doc, "summary", "ag-tool-sum");
    sum.appendChild(el(doc, "span", "ag-tag", toolTag(ev.name)));
    sum.appendChild(el(doc, "span", "ag-tool-name", String(ev.name || "tool")));
    sum.appendChild(el(doc, "span", "ag-tool-arg", formatToolSummary(ev.name, ev.arguments)));
    var status = el(doc, "span", "badge ag-tool-st", "running");
    sum.appendChild(status);
    det.appendChild(sum);

    var body = el(doc, "div", "ag-tool-body");
    body.appendChild(el(doc, "div", "ag-sub-k", "Arguments"));
    body.appendChild(el(doc, "pre", "ag-pre", JSON.stringify(ev.arguments || {}, null, 2)));
    var outHead = el(doc, "div", "ag-sub-k", "Output");
    var outPre = el(doc, "pre", "ag-pre", "Running ...");
    body.appendChild(outHead);
    body.appendChild(outPre);
    det.appendChild(body);
    return { root: det, status: status, outPre: outPre };
  }

  function updateToolCard(card, ev) {
    if (!card) { return; }
    var ok = ev.ok === true;
    var ms = (typeof ev.duration_ms === "number" && isFinite(ev.duration_ms)) ? (" · " + Math.round(ev.duration_ms) + " ms") : "";
    card.status.textContent = (ok ? "ok" : "denied / error") + ms;
    card.status.className = "badge ag-tool-st " + (ok ? "up" : "down");
    card.outPre.textContent = String(ev.output || (ok ? "(no output)" : "Tool failed."));
  }

  function renderApprovalCard(doc, ev, onDecision) {
    var card = el(doc, "div", "ag-ask");
    card.setAttribute("role", "region");
    /* Task 4 (agent-web.js) re-labels web / MCP approvals only. Workspace write tools keep the exact
       "Approve workspace write" / "Approve write" wording, and with agent-web.js absent nothing changes. */
    var evName = String((ev && ev.name) || "");
    var meta = null;
    if ((evName === "web_fetch" || evName === "web_search" || evName.indexOf("mcp__") === 0)
        && root.BLineAgentWeb && typeof root.BLineAgentWeb.formatApprovalMeta === "function") {
      meta = root.BLineAgentWeb.formatApprovalMeta(ev);
    }
    card.setAttribute("aria-label", meta ? String(meta.ariaLabel) : "Approve workspace write");

    var head = el(doc, "div", "ag-ask-head");
    head.appendChild(el(doc, "span", "badge warn", "Approval needed"));
    head.appendChild(el(doc, "strong", null, meta
      ? String(meta.summary)
      : String(ev.summary || ("Approve " + (ev.name || "write")))));
    if (ev.workspace || ev.path) {
      head.appendChild(el(doc, "span", "mono muted", (ev.workspace ? ev.workspace + ":" : "") + (ev.path || "")));
    }
    card.appendChild(head);

    if (typeof ev.diff === "string" && ev.diff) {
      card.appendChild(renderDiffLines(doc, ev.diff));
    }

    var row = el(doc, "div", "ag-ask-actions");
    var approveBtn = el(doc, "button", "primary", meta ? String(meta.approveButtonText) : "Approve write");
    approveBtn.type = "button";
    var denyBtn = el(doc, "button", "danger", "Deny");
    denyBtn.type = "button";
    var stateLabel = el(doc, "span", "ag-ask-meta", "");
    row.appendChild(approveBtn);
    row.appendChild(denyBtn);
    row.appendChild(stateLabel);
    card.appendChild(row);

    var resolved = false;
    var timer = null;
    var left = (typeof ev.timeout_s === "number" && ev.timeout_s > 0) ? Math.ceil(ev.timeout_s) : 300;
    function tick() {
      if (resolved) { return; }
      stateLabel.textContent = "Auto-denies in " + Math.max(0, left) + "s";
      if (left > 0) {
        left -= 1;
        timer = setTimeout(tick, 1000);
      }
    }
    tick();

    function finish(label, cls) {
      resolved = true;
      if (timer) { clearTimeout(timer); timer = null; }
      approveBtn.disabled = true;
      denyBtn.disabled = true;
      stateLabel.textContent = label;
      stateLabel.className = "ag-ask-meta" + (cls ? " " + cls : "");
    }

    function submit(decision) {
      if (resolved) { return; }
      approveBtn.disabled = true;
      denyBtn.disabled = true;
      stateLabel.textContent = decision === "approve" ? "Approving ..." : "Denying ...";
      onDecision(ev.approval_id, decision, function (ok, errText) {
        if (!ok && !resolved) {
          approveBtn.disabled = false;
          denyBtn.disabled = false;
          stateLabel.textContent = errText || "Decision failed";
          stateLabel.className = "ag-ask-meta bad";
        }
      });
    }

    approveBtn.addEventListener("click", function () { submit("approve"); });
    denyBtn.addEventListener("click", function () { submit("deny"); });

    return { root: card, resolve: finish };
  }

  function create(host) {
    var doc = (host && host.document) || root.document;
    var fetchFn = (host && host.fetch) || root.fetch.bind(root);
    var st = {
      enabled: false,
      config: null,
      mode: "chat",
      workspace: "",
      activeTurnId: null,
      controller: null
    };

    function getHeaders(withJson) {
      var h = (host && host.getHeaders) ? host.getHeaders() : {};
      var out = {}, k;
      for (k in h) { if (Object.prototype.hasOwnProperty.call(h, k)) { out[k] = h[k]; } }
      if (withJson) { out["Content-Type"] = "application/json"; }
      return out;
    }

    function updateUi() {
      var bar = doc.getElementById("agent-bar");
      var hint = doc.getElementById("agent-mode-hint");
      var wsSel = doc.getElementById("agent-ws-select");
      var wsWrap = doc.getElementById("agent-ws-wrap");
      if (!bar) { return; }
      setHidden(bar, !st.enabled);
      if (!st.enabled) { return; }

      var modes = ["chat", "plan", "ask"];
      var i, btn;
      for (i = 0; i < modes.length; i += 1) {
        btn = doc.getElementById("mode-" + modes[i]);
        if (btn) {
          btn.setAttribute("aria-pressed", st.mode === modes[i] ? "true" : "false");
        }
      }
      if (wsSel && st.config && Array.isArray(st.config.workspaces)) {
        clearNode(wsSel);
        for (i = 0; i < st.config.workspaces.length; i += 1) {
          var w = st.config.workspaces[i];
          var opt = el(doc, "option", null, w.name || w.id);
          opt.value = w.id || w.name || "";
          wsSel.appendChild(opt);
        }
        if (st.config.workspaces.length > 0) {
          if (!st.workspace) { st.workspace = st.config.workspaces[0].id || ""; }
          wsSel.value = st.workspace;
          setHidden(wsWrap, false);
        } else {
          setHidden(wsWrap, true);
        }
      }
      if (hint) {
        var caps = capabilityLabels(st.config, st.mode);
        if (st.mode === "plan") {
          hint.textContent = caps
            ? ("Read-only tools: " + caps + " (cannot edit files)")
            : "Read-only workspace tools (cannot edit files)";
          hint.className = "badge up";
        } else if (st.mode === "ask") {
          hint.textContent = caps
            ? ("Approve diff before every file write \u00b7 " + caps)
            : "Approve diff before every file write";
          hint.className = "badge warn";
        } else {
          hint.textContent = "Plain chat (no tools)";
          hint.className = "badge";
        }
      }
    }

    function setMode(mode) {
      if (mode !== "chat" && mode !== "plan" && mode !== "ask") { return; }
      if (!st.enabled && mode !== "chat") { return; }
      st.mode = mode;
      updateUi();
    }

    function fetchConfig() {
      return fetchFn(END_AGENT_CONFIG, { method: "GET", headers: getHeaders(false), cache: "no-store" })
        .then(function (resp) {
          if (!resp.ok) {
            st.enabled = false;
            st.config = null;
            st.mode = "chat";
            st.workspace = "";
            updateUi();
            return null;
          }
          return resp.json().then(function (cfg) {
            st.config = (cfg && typeof cfg === "object") ? cfg : null;
            st.enabled = !!(st.config && st.config.enabled === true);
            st.mode = "chat";
            st.workspace = (st.config && Array.isArray(st.config.workspaces) && st.config.workspaces.length)
              ? (st.config.workspaces[0].id || "") : "";
            updateUi();
            return st.config;
          });
        })
        .catch(function () {
          st.enabled = false;
          st.config = null;
          st.mode = "chat";
          updateUi();
          return null;
        });
    }

    function decideApproval(approvalId, decision, done) {
      return fetchFn(END_AGENT_APPROVE, {
        method: "POST",
        headers: getHeaders(true),
        cache: "no-store",
        body: JSON.stringify({ approval_id: approvalId, decision: decision })
      }).then(function (resp) {
        if (resp.ok) {
          if (done) { done(true, ""); }
          return true;
        }
        return resp.text().then(function (t) {
          if (done) { done(false, "HTTP " + resp.status + (t ? "" : "")); }
          return false;
        });
      }).catch(function () {
        if (done) { done(false, "Cannot reach " + END_AGENT_APPROVE); }
        return false;
      });
    }

    function stopTurn() {
      var tid = st.activeTurnId;
      if (tid) {
        fetchFn(END_AGENT_STOP, {
          method: "POST",
          headers: getHeaders(true),
          cache: "no-store",
          body: JSON.stringify({ turn_id: tid })
        }).catch(function () { /* best effort */ });
      }
      if (st.controller) {
        try { st.controller.abort(); } catch (err) { /* settled */ }
      }
    }

    function sendTurn(turn, payload, callbacks) {
      var ctrl = new AbortController();
      st.controller = ctrl;
      st.activeTurnId = null;

      var toolsWrap = el(doc, "div", "ag-events");
      turn.root.insertBefore(toolsWrap, turn.body);
      var toolCards = {};
      var toolCallsById = {};
      var askCards = {};
      var finalText = "";
      var aborted = false;

      function handleEvent(ev) {
        if (!ev || ev.type === "done") { return; }
        if (ev.type === "turn_start") {
          st.activeTurnId = ev.turn_id || null;
          return;
        }
        if (ev.type === "delta") {
          if (ev.reasoning) { callbacks.appendReasoning(turn, ev.reasoning); }
          if (ev.content) { callbacks.appendContent(turn, ev.content); }
          return;
        }
        if (ev.type === "usage" && ev.usage) {
          turn.usage = ev.usage;
          return;
        }
        if (ev.type === "tool_call") {
          var tc = renderToolCard(doc, ev);
          toolCards[ev.tool_call_id] = tc;
          toolCallsById[ev.tool_call_id] = ev;
          toolsWrap.appendChild(tc.root);
          return;
        }
        if (ev.type === "tool_result") {
          updateToolCard(toolCards[ev.tool_call_id], ev);
          if (root.BLineAgentWeb && typeof root.BLineAgentWeb.extractUsedSkill === "function"
              && typeof callbacks.onUsedSkill === "function") {
            var usedSkill = root.BLineAgentWeb.extractUsedSkill(toolCallsById[ev.tool_call_id], ev);
            if (usedSkill) { callbacks.onUsedSkill(usedSkill); }
          }
          return;
        }
        if (ev.type === "approval_required") {
          var ac = renderApprovalCard(doc, ev, decideApproval);
          askCards[ev.approval_id] = ac;
          toolsWrap.appendChild(ac.root);
          return;
        }
        if (ev.type === "approval_resolved") {
          var card = askCards[ev.approval_id];
          if (card) {
            var lbl = ev.decision === "approved" ? "Approved"
              : (ev.decision === "timeout" ? "Timed out (denied)"
                : (ev.decision === "cancelled" ? "Cancelled" : "Denied"));
            card.resolve(lbl, ev.decision === "approved" ? "ok" : "bad");
          }
          return;
        }
        if (ev.type === "notice" && ev.message) {
          toolsWrap.appendChild(el(doc, "div", "ag-notice", String(ev.message)));
          return;
        }
        if (ev.type === "error" && ev.message) {
          toolsWrap.appendChild(el(doc, "div", "err-line", String(ev.message)));
          return;
        }
        if (ev.type === "turn_end") {
          if (ev.usage) { turn.usage = ev.usage; }
          if (ev.finish_reason) { turn.finish = String(ev.finish_reason); }
          if (typeof ev.content === "string" && ev.content) { finalText = ev.content; }
          if (ev.finish_reason === "stopped") { aborted = true; }
        }
      }

      return fetchFn(END_AGENT_TURN, {
        method: "POST",
        headers: getHeaders(true),
        body: JSON.stringify(payload),
        signal: ctrl.signal,
        cache: "no-store"
      }).then(function (resp) {
        if (!resp.ok) {
          return resp.text().then(function (t) {
            var m = callbacks.httpErrorText(resp.status, t);
            callbacks.finishAssistantTurn(turn, false, m);
            callbacks.setChatMsg(m, "bad");
            return null;
          });
        }
        if (!resp.body || !resp.body.getReader) {
          callbacks.finishAssistantTurn(turn, false, "This browser gave no readable stream body.");
          return null;
        }
        var reader = resp.body.getReader();
        var decoder = new TextDecoder("utf-8");
        var buf = "";

        function pump() {
          return reader.read().then(function (r) {
            if (r.done) { return true; }
            var drained = sseDrain(buf, decoder.decode(r.value, { stream: true }));
            buf = drained.rest;
            var i;
            for (i = 0; i < drained.events.length; i += 1) {
              handleEvent(parseAgentEvent(sseDataOf(drained.events[i])));
            }
            return false;
          });
        }

        function loop() {
          return pump().then(function (done) { return done ? null : loop(); });
        }

        return loop().then(function () {
          try { decoder.decode(new Uint8Array(0), { stream: false }); } catch (err) { /* flush */ }
          if (buf !== "") {
            handleEvent(parseAgentEvent(sseDataOf(buf)));
            buf = "";
          }
          callbacks.finishAssistantTurn(turn, aborted, "");
          callbacks.onAssistantComplete(finalText || turn.content);
        });
      }).catch(function (err) {
        if (err && err.name === "AbortError") {
          callbacks.finishAssistantTurn(turn, true, "");
        } else {
          callbacks.finishAssistantTurn(turn, false, "Agent stream failed: " + (err && err.message ? err.message : String(err)));
        }
      }).then(function () {
        st.controller = null;
        st.activeTurnId = null;
        callbacks.onDone();
      });
    }

    function wireControls() {
      var modes = ["chat", "plan", "ask"];
      var i, btn;
      for (i = 0; i < modes.length; i += 1) {
        (function (m) {
          btn = doc.getElementById("mode-" + m);
          if (btn) { btn.addEventListener("click", function () { setMode(m); }); }
        }(modes[i]));
      }
      var wsSel = doc.getElementById("agent-ws-select");
      if (wsSel) {
        wsSel.addEventListener("change", function () { st.workspace = wsSel.value; });
      }
      updateUi();
    }

    function reset() {
      stopTurn();
      st.enabled = false;
      st.config = null;
      st.mode = "chat";
      st.workspace = "";
      st.activeTurnId = null;
      st.controller = null;
      updateUi();
    }

    return {
      state: st,
      fetchConfig: fetchConfig,
      setMode: setMode,
      sendTurn: sendTurn,
      decideApproval: decideApproval,
      stopTurn: stopTurn,
      wireControls: wireControls,
      reset: reset
    };
  }

  var api = {
    END_AGENT_CONFIG: END_AGENT_CONFIG,
    END_AGENT_TURN: END_AGENT_TURN,
    END_AGENT_APPROVE: END_AGENT_APPROVE,
    END_AGENT_STOP: END_AGENT_STOP,
    normalizeEol: normalizeEol,
    sseDrain: sseDrain,
    sseDataOf: sseDataOf,
    parseAgentEvent: parseAgentEvent,
    toolTag: toolTag,
    formatToolSummary: formatToolSummary,
    renderDiffLines: renderDiffLines,
    renderToolCard: renderToolCard,
    updateToolCard: updateToolCard,
    renderApprovalCard: renderApprovalCard,
    create: create
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  root.BLineAgent = api;
}(typeof window !== "undefined" ? window : globalThis));
