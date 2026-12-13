/* SPDX-License-Identifier: Apache-2.0
 * Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
 *
 * B-Line Chat Core UI (served from GET /ui/assets/chat.js):
 * conversation sidebar with persistent history (disk on loopback, IndexedDB on non-loopback),
 * inline rename/delete, search, system prompts & presets, sampling controls, context meter,
 * client-side Markdown & JSON export/import with path/secret redaction, streaming SSE,
 * per-model reasoning controls, and safe DOM-only Markdown rendering.
 *
 * Security invariants:
 *   * Zero external URLs, zero eval/Function, zero document.write, zero HTML sinks.
 *   * Zero localStorage / sessionStorage access (auth headers come from BLineCore.auth.bearer()).
 *   * Never stores the API key in IndexedDB, disk chats, presets, URLs, or exports.
 *   * Markdown links allow strictly http(s) schemes with target="_blank" rel="noopener noreferrer".
 */
(function () {
  "use strict";

  var Core = window.BLineCore;
  if (!Core) { return; }

  var dom = Core.dom;
  var $ = dom.$;
  var el = dom.el;
  var clearNode = dom.clearNode;
  var setHidden = dom.setHidden;
  var setText = dom.setText;
  var setMsg = dom.setMsg;
  var num = dom.num;
  var groupDigits = dom.groupDigits;
  var normalizeEol = dom.normalizeEol;
  var copyButton = dom.copyButton;
  var downloadBlob = dom.downloadBlob;
  var bearer = Core.auth.bearer;
  var redactKey = Core.auth.redactKey;
  var state = Core.state;
  var effortsForModel = Core.models.effortsForModel;
  var modelSupportsVision = Core.models.modelSupportsVision;
  var maxModelLenForModel = Core.models.maxModelLenForModel;
  var httpErrorText = Core.httpErrorText;

  /* ------------------------------ endpoints & constants ------------------------------ */
  var END_CHAT = "/v1/chat/completions";
  var END_CHATS = "/ui/api/chats";
  var END_PRESETS = "/ui/api/presets";
  var MAX_HISTORY = 40;
  var MAX_IMAGE_BYTES = 20 * 1024 * 1024;
  var MAX_IMPORT_BYTES = 4 * 1024 * 1024;
  var MAX_IMPORT_CHATS = 100;
  var MAX_TITLE_LEN = 120;
  var MAX_SYSTEM_PROMPT_LEN = 32768;
  var MAX_PRESET_NAME_LEN = 80;
  var IDB_NAME = "bline_chats_v1";
  var IDB_VERSION = 1;

  var BUILTIN_PRESETS = [
    {
      id: "default",
      name: "Default",
      builtin: true,
      system_prompt: "",
      temperature: null,
      top_p: null,
      max_tokens: null,
      reasoning_effort: null
    },
    {
      id: "concise",
      name: "Concise",
      builtin: true,
      system_prompt: "Be concise and direct. Give the answer first, then brief supporting detail only if needed.",
      temperature: 0.4,
      top_p: 0.9,
      max_tokens: null,
      reasoning_effort: null
    },
    {
      id: "coding",
      name: "Coding",
      builtin: true,
      system_prompt: "You are a careful software engineer. Write clear, minimal, correct code with explicit edge-case handling and concrete verification steps.",
      temperature: 0.2,
      top_p: 0.9,
      max_tokens: null,
      reasoning_effort: null
    },
    {
      id: "reviewer",
      name: "Reviewer",
      builtin: true,
      system_prompt: "You are an independent code and design reviewer. Focus on bugs, security flaws, edge cases, and regressions first; cite exact locations and propose minimal fixes.",
      temperature: 0.2,
      top_p: 0.9,
      max_tokens: null,
      reasoning_effort: null
    }
  ];

  var STARTER_PROMPTS = [
    "Explain the architecture of a project step by step.",
    "Write a concise Python script with edge-case tests.",
    "Review this snippet for security and performance bugs."
  ];

  /* ------------------------------------ chat state ----------------------------------- */
  var chatState = {
    storageMode: "browser",       /* "disk" on loopback, "browser" on non-loopback */
    chats: [],                    /* sidebar summaries: [{id, rev, title, model, preset_id, updated_at, message_count, preview, match_snippet?}] */
    activeChat: null,             /* full active chat object or null (unsaved draft) */
    draft: null,                  /* unsaved new chat settings/title */
    presets: [],                  /* custom saved presets */
    builtins: BUILTIN_PRESETS.slice(),
    presetsRev: 0,
    searchQuery: "",
    searchTimer: null,
    renamingId: null,
    confirmDeleteId: null,
    confirmClearAll: false,
    sidebarCollapsed: false,
    settingsOpen: false,
    lastUsage: null,
    saving: false
  };

  function makeEmptyChat(model) {
    return {
      schema_version: 1,
      id: "",
      rev: 0,
      title: "New chat",
      model: model || state.model || "",
      preset_id: "default",
      system_prompt: "",
      params: {
        reasoning_effort: null,
        temperature: null,
        top_p: null,
        max_tokens: null
      },
      created_at: Date.now() / 1000,
      updated_at: Date.now() / 1000,
      messages: []
    };
  }
  chatState.draft = makeEmptyChat("");

  function currentChatObj() {
    return chatState.activeChat || chatState.draft;
  }

  function makeSafeId(prefix) {
    var rnd = Math.floor(Math.random() * 0xffffffff).toString(16);
    while (rnd.length < 8) { rnd = "0" + rnd; }
    return (prefix || "c") + "-" + String(Date.now()) + "-" + rnd;
  }

  /* --------------------------------- IndexedDB store ---------------------------------
     Used on non-loopback team binds (or when server disk storage is off). Never writes
     the API key. Falls back to an in-memory map if indexedDB is unavailable. */
  var memChats = {};
  var memPresets = [];
  var idbPromise = null;

  function hasIdb() {
    return typeof indexedDB !== "undefined" && indexedDB !== null && typeof indexedDB.open === "function";
  }

  function openIdb() {
    if (!hasIdb()) { return Promise.resolve(null); }
    if (idbPromise) { return idbPromise; }
    idbPromise = new Promise(function (resolve) {
      try {
        var req = indexedDB.open(IDB_NAME, IDB_VERSION);
        req.addEventListener("upgradeneeded", function (ev) {
          var db = ev.target.result;
          if (!db.objectStoreNames.contains("chats")) {
            db.createObjectStore("chats", { keyPath: "id" });
          }
          if (!db.objectStoreNames.contains("presets")) {
            db.createObjectStore("presets", { keyPath: "key" });
          }
        });
        req.addEventListener("success", function () { resolve(req.result); });
        req.addEventListener("error", function () { idbPromise = null; resolve(null); });
      } catch (err) {
        idbPromise = null;
        resolve(null);
      }
    });
    return idbPromise;
  }

  function idbGetAllChats() {
    return openIdb().then(function (db) {
      if (!db) {
        var out = [], k;
        for (k in memChats) { if (Object.prototype.hasOwnProperty.call(memChats, k)) { out.push(memChats[k]); } }
        return out;
      }
      return new Promise(function (resolve) {
        try {
          var tx = db.transaction("chats", "readonly");
          var req = tx.objectStore("chats").getAll();
          req.addEventListener("success", function () { resolve(Array.isArray(req.result) ? req.result : []); });
          req.addEventListener("error", function () { resolve([]); });
        } catch (err) { resolve([]); }
      });
    });
  }

  function idbGetChat(id) {
    return openIdb().then(function (db) {
      if (!db) { return Object.prototype.hasOwnProperty.call(memChats, id) ? memChats[id] : null; }
      return new Promise(function (resolve) {
        try {
          var tx = db.transaction("chats", "readonly");
          var req = tx.objectStore("chats").get(id);
          req.addEventListener("success", function () { resolve(req.result || null); });
          req.addEventListener("error", function () { resolve(null); });
        } catch (err) { resolve(null); }
      });
    });
  }

  function idbPutChat(doc) {
    var copy = JSON.parse(JSON.stringify(doc));
    memChats[copy.id] = copy;
    return openIdb().then(function (db) {
      if (!db) { return copy; }
      return new Promise(function (resolve) {
        try {
          var tx = db.transaction("chats", "readwrite");
          tx.objectStore("chats").put(copy);
          tx.addEventListener("complete", function () { resolve(copy); });
          tx.addEventListener("error", function () { resolve(copy); });
        } catch (err) { resolve(copy); }
      });
    });
  }

  function idbDeleteChat(id) {
    delete memChats[id];
    return openIdb().then(function (db) {
      if (!db) { return true; }
      return new Promise(function (resolve) {
        try {
          var tx = db.transaction("chats", "readwrite");
          tx.objectStore("chats").delete(id);
          tx.addEventListener("complete", function () { resolve(true); });
          tx.addEventListener("error", function () { resolve(false); });
        } catch (err) { resolve(false); }
      });
    });
  }

  function idbClearChats() {
    memChats = {};
    return openIdb().then(function (db) {
      if (!db) { return true; }
      return new Promise(function (resolve) {
        try {
          var tx = db.transaction("chats", "readwrite");
          tx.objectStore("chats").clear();
          tx.addEventListener("complete", function () { resolve(true); });
          tx.addEventListener("error", function () { resolve(false); });
        } catch (err) { resolve(false); }
      });
    });
  }

  function idbGetPresets() {
    return openIdb().then(function (db) {
      if (!db) { return memPresets.slice(); }
      return new Promise(function (resolve) {
        try {
          var tx = db.transaction("presets", "readonly");
          var req = tx.objectStore("presets").get("custom");
          req.addEventListener("success", function () {
            var rec = req.result;
            resolve(rec && Array.isArray(rec.presets) ? rec.presets : []);
          });
          req.addEventListener("error", function () { resolve([]); });
        } catch (err) { resolve([]); }
      });
    });
  }

  function idbPutPresets(list) {
    var copy = JSON.parse(JSON.stringify(list || []));
    memPresets = copy;
    return openIdb().then(function (db) {
      if (!db) { return copy; }
      return new Promise(function (resolve) {
        try {
          var tx = db.transaction("presets", "readwrite");
          tx.objectStore("presets").put({ key: "custom", presets: copy, updated_at: Date.now() / 1000 });
          tx.addEventListener("complete", function () { resolve(copy); });
          tx.addEventListener("error", function () { resolve(copy); });
        } catch (err) { resolve(copy); }
      });
    });
  }

  /* --------------------------------- unified store API ------------------------------- */
  function summaryOfChat(doc, snippet) {
    var msgs = Array.isArray(doc.messages) ? doc.messages : [];
    var preview = "", i;
    for (i = msgs.length - 1; i >= 0; i -= 1) {
      if (msgs[i] && typeof msgs[i].content === "string" && msgs[i].content.trim()) {
        preview = msgs[i].content.replace(/\s+/g, " ").trim().slice(0, 100);
        break;
      }
    }
    var out = {
      id: doc.id,
      rev: doc.rev || 1,
      title: doc.title || "New chat",
      model: doc.model || "",
      preset_id: doc.preset_id || "default",
      created_at: doc.created_at || 0,
      updated_at: doc.updated_at || 0,
      message_count: msgs.length,
      preview: preview
    };
    if (snippet !== undefined && snippet !== null) { out.match_snippet = snippet; }
    return out;
  }

  function searchSnippetOf(doc, needleLower) {
    var t = String(doc.title || "");
    if (t.toLowerCase().indexOf(needleLower) >= 0) { return t.slice(0, 120); }
    var sp = String(doc.system_prompt || "");
    var pos = sp.toLowerCase().indexOf(needleLower);
    if (pos >= 0) {
      return sp.slice(Math.max(0, pos - 30), pos + 80).replace(/\s+/g, " ").trim();
    }
    var msgs = Array.isArray(doc.messages) ? doc.messages : [];
    var i, c;
    for (i = 0; i < msgs.length; i += 1) {
      c = (msgs[i] && typeof msgs[i].content === "string") ? msgs[i].content : "";
      pos = c.toLowerCase().indexOf(needleLower);
      if (pos >= 0) {
        return c.slice(Math.max(0, pos - 30), pos + 80).replace(/\s+/g, " ").trim();
      }
    }
    return null;
  }

  function apiListChats(query) {
    var q = String(query || "").trim();
    return fetch(END_CHATS + (q ? ("?q=" + encodeURIComponent(q)) : ""), { method: "GET", headers: bearer(), cache: "no-store" }).then(function (resp) {
      if (!resp.ok) {
        chatState.storageMode = "browser";
        return browserListChats(q);
      }
      return resp.json().then(function (data) {
        if (data && data.storage === "disk" && Array.isArray(data.chats)) {
          chatState.storageMode = "disk";
          return data.chats;
        }
        chatState.storageMode = "browser";
        return browserListChats(q);
      });
    }).catch(function () {
      chatState.storageMode = "browser";
      return browserListChats(q);
    });
  }

  function browserListChats(query) {
    var needle = String(query || "").trim().toLowerCase();
    return idbGetAllChats().then(function (all) {
      var out = [], i, doc, sn;
      for (i = 0; i < all.length; i += 1) {
        doc = all[i];
        if (!doc || typeof doc !== "object" || typeof doc.id !== "string") { continue; }
        if (needle) {
          sn = searchSnippetOf(doc, needle);
          if (sn === null) { continue; }
          out.push(summaryOfChat(doc, sn));
        } else {
          out.push(summaryOfChat(doc));
        }
      }
      out.sort(function (a, b) { return (b.updated_at || 0) - (a.updated_at || 0); });
      return out;
    });
  }

  function storeListChats(query) {
    if (chatState.storageMode === "disk") {
      return apiListChats(query);
    }
    return browserListChats(query);
  }

  function storeGetChat(id) {
    if (chatState.storageMode === "disk") {
      return fetch(END_CHATS + "/" + encodeURIComponent(id), {
        method: "GET", headers: bearer(), cache: "no-store"
      }).then(function (resp) {
        if (!resp.ok) { return null; }
        return resp.json();
      }).catch(function () { return null; });
    }
    return idbGetChat(id);
  }

  function storeCreateChat(payload) {
    if (chatState.storageMode === "disk") {
      var hdrs = bearer();
      hdrs["Content-Type"] = "application/json";
      var body = {
        title: payload.title || "New chat",
        model: payload.model || state.model || "",
        preset_id: payload.preset_id || "default",
        system_prompt: payload.system_prompt || "",
        params: payload.params || {},
        messages: Array.isArray(payload.messages) ? payload.messages : []
      };
      if (payload.id) { body.id = payload.id; }
      return fetch(END_CHATS, {
        method: "POST", headers: hdrs, cache: "no-store", body: JSON.stringify(body)
      }).then(function (resp) {
        return resp.json().then(function (data) {
          if (!resp.ok) {
            var err = new Error((data && data.error && data.error.message) || ("HTTP " + resp.status));
            err.status = resp.status;
            err.data = data;
            throw err;
          }
          return data;
        });
      });
    }
    var now = Date.now() / 1000;
    var doc = {
      schema_version: 1,
      id: payload.id || makeSafeId("c"),
      rev: 1,
      title: String(payload.title || "New chat").slice(0, MAX_TITLE_LEN),
      model: String(payload.model || state.model || ""),
      preset_id: String(payload.preset_id || "default"),
      system_prompt: String(payload.system_prompt || "").slice(0, MAX_SYSTEM_PROMPT_LEN),
      params: Object.assign({ reasoning_effort: null, temperature: null, top_p: null, max_tokens: null }, payload.params || {}),
      created_at: payload.created_at || now,
      updated_at: now,
      messages: Array.isArray(payload.messages) ? payload.messages.slice(-MAX_HISTORY) : []
    };
    return idbPutChat(doc);
  }

  function storePutChat(doc) {
    if (chatState.storageMode === "disk") {
      var hdrs = bearer();
      hdrs["Content-Type"] = "application/json";
      var body = {
        title: doc.title,
        model: doc.model,
        preset_id: doc.preset_id,
        system_prompt: doc.system_prompt,
        params: doc.params,
        messages: doc.messages,
        expected_rev: doc.rev || 1
      };
      return fetch(END_CHATS + "/" + encodeURIComponent(doc.id), {
        method: "PUT", headers: hdrs, cache: "no-store", body: JSON.stringify(body)
      }).then(function (resp) {
        return resp.json().then(function (data) {
          if (resp.status === 409 && data && data.current) {
            var err = new Error("This chat changed in another tab; a conflict backup was saved and the latest version was loaded.");
            err.status = 409;
            err.current = data.current;
            throw err;
          }
          if (!resp.ok) {
            var e2 = new Error((data && data.error && data.error.message) || ("HTTP " + resp.status));
            e2.status = resp.status;
            throw e2;
          }
          return data;
        });
      });
    }
    var updated = Object.assign({}, doc, {
      rev: (doc.rev || 0) + 1,
      updated_at: Date.now() / 1000
    });
    return idbPutChat(updated);
  }

  function storeDeleteChat(id) {
    if (chatState.storageMode === "disk") {
      return fetch(END_CHATS + "/" + encodeURIComponent(id), {
        method: "DELETE", headers: bearer(), cache: "no-store"
      }).then(function (resp) { return resp.ok; }).catch(function () { return false; });
    }
    return idbDeleteChat(id);
  }

  function storeClearChats() {
    if (chatState.storageMode === "disk") {
      return fetch(END_CHATS, {
        method: "DELETE", headers: bearer(), cache: "no-store"
      }).then(function (resp) { return resp.ok; }).catch(function () { return false; });
    }
    return idbClearChats();
  }

  function storeLoadPresets() {
    return fetch(END_PRESETS, { method: "GET", headers: bearer(), cache: "no-store" }).then(function (resp) {
      if (!resp.ok) {
        return idbGetPresets().then(function (list) {
          chatState.builtins = BUILTIN_PRESETS.slice();
          chatState.presets = list;
          chatState.presetsRev = 0;
        });
      }
      return resp.json().then(function (data) {
        if (data && Array.isArray(data.builtins) && data.builtins.length) {
          chatState.builtins = data.builtins;
        } else {
          chatState.builtins = BUILTIN_PRESETS.slice();
        }
        if (data && data.storage === "disk") {
          chatState.presets = Array.isArray(data.presets) ? data.presets : [];
          chatState.presetsRev = typeof data.rev === "number" ? data.rev : 0;
        } else {
          return idbGetPresets().then(function (list) {
            chatState.presets = list;
            chatState.presetsRev = 0;
          });
        }
      });
    }).catch(function () {
      return idbGetPresets().then(function (list) {
        chatState.builtins = BUILTIN_PRESETS.slice();
        chatState.presets = list;
        chatState.presetsRev = 0;
      });
    });
  }

  function storeSavePresets(list) {
    if (chatState.storageMode === "disk") {
      var hdrs = bearer();
      hdrs["Content-Type"] = "application/json";
      return fetch(END_PRESETS, {
        method: "PUT", headers: hdrs, cache: "no-store",
        body: JSON.stringify({ presets: list, expected_rev: chatState.presetsRev })
      }).then(function (resp) {
        return resp.json().then(function (data) {
          if (!resp.ok) {
            throw new Error((data && data.error && data.error.message) || ("HTTP " + resp.status));
          }
          chatState.presets = Array.isArray(data.presets) ? data.presets : list;
          chatState.presetsRev = typeof data.rev === "number" ? data.rev : (chatState.presetsRev + 1);
          return chatState.presets;
        });
      });
    }
    return idbPutPresets(list).then(function (saved) {
      chatState.presets = saved;
      return saved;
    });
  }

  /* --------------------------------- SSE parsing ------------------------------------- */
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
    var lines = block.split("\n");
    var data = [];
    var i, line;
    for (i = 0; i < lines.length; i += 1) {
      line = lines[i];
      if (line.charAt(line.length - 1) === "\r") { line = line.slice(0, -1); }
      if (line === "") { continue; }
      if (line.charAt(0) === ":") { continue; }
      if (line.indexOf("data:") === 0) {
        var v = line.slice(5);
        if (v.charAt(0) === " ") { v = v.slice(1); }
        data.push(v);
      }
    }
    return data.join("\n");
  }

  function applySSEPayload(payload) {
    var rec = { done: false, reasoning: "", content: "", usage: null, finish: "", error: "" };
    if (payload === "") { return rec; }
    if (payload === "[DONE]") { rec.done = true; return rec; }
    var obj;
    try { obj = JSON.parse(payload); } catch (err) { rec.error = "malformed-json"; return rec; }
    var choices = (obj && Array.isArray(obj.choices)) ? obj.choices : [];
    var c0 = choices.length ? choices[0] : null;
    var delta = (c0 && c0.delta) ? c0.delta : {};
    if (typeof delta.reasoning === "string") { rec.reasoning = delta.reasoning; }
    else if (typeof delta.reasoning_content === "string") { rec.reasoning = delta.reasoning_content; }
    if (typeof delta.content === "string") { rec.content = delta.content; }
    if (c0 && typeof c0.finish_reason === "string") { rec.finish = c0.finish_reason; }
    if (obj && obj.usage && typeof obj.usage === "object") { rec.usage = obj.usage; }
    return rec;
  }

  /* ----------------------- safe DOM-only Markdown renderer ---------------------------
     Zero HTML parsing: supports headings, paragraphs, fenced code blocks with Copy button,
     blockquotes, pipe tables, lists, horizontal rules, inline code, bold, italic,
     strikethrough, and strictly http(s) links with rel="noopener noreferrer". */
  function isSafeHref(url) {
    var s = String(url || "").trim();
    return /^https?:\/\/[^\s<>"]+$/i.test(s);
  }

  function appendInlineMarkdown(parent, text) {
    var s = String(text || "");
    var i = 0, n = s.length, plain = "";
    function flush() {
      if (plain) {
        parent.appendChild(document.createTextNode(plain));
        plain = "";
      }
    }
    while (i < n) {
      var ch = s.charAt(i);
      if (ch === "`") {
        var endTick = s.indexOf("`", i + 1);
        if (endTick > i + 1) {
          flush();
          parent.appendChild(el("code", null, s.slice(i + 1, endTick)));
          i = endTick + 1;
          continue;
        }
      }
      if (ch === "[") {
        var closeBracket = s.indexOf("]", i + 1);
        if (closeBracket > i + 1 && closeBracket + 1 < n && s.charAt(closeBracket + 1) === "(") {
          var closeParen = s.indexOf(")", closeBracket + 2);
          if (closeParen > closeBracket + 2) {
            var label = s.slice(i + 1, closeBracket);
            var href = s.slice(closeBracket + 2, closeParen).trim();
            if (isSafeHref(href)) {
              flush();
              var a = el("a", "md-link");
              a.setAttribute("href", href);
              a.setAttribute("target", "_blank");
              a.setAttribute("rel", "noopener noreferrer");
              appendInlineMarkdown(a, label);
              parent.appendChild(a);
              i = closeParen + 1;
              continue;
            }
          }
        }
      }
      if (ch === "~" && i + 1 < n && s.charAt(i + 1) === "~") {
        var endDel = s.indexOf("~~", i + 2);
        if (endDel > i + 2) {
          flush();
          var del = el("del");
          appendInlineMarkdown(del, s.slice(i + 2, endDel));
          parent.appendChild(del);
          i = endDel + 2;
          continue;
        }
      }
      if (ch === "*" && i + 1 < n && s.charAt(i + 1) === "*") {
        var endBold = s.indexOf("**", i + 2);
        if (endBold > i + 2) {
          flush();
          var strong = el("strong");
          appendInlineMarkdown(strong, s.slice(i + 2, endBold));
          parent.appendChild(strong);
          i = endBold + 2;
          continue;
        }
      }
      if (ch === "*" && (i + 1 < n && s.charAt(i + 1) !== " " && s.charAt(i + 1) !== "*")) {
        var endEm = s.indexOf("*", i + 1);
        if (endEm > i + 1 && s.charAt(endEm - 1) !== " ") {
          flush();
          var em = el("em");
          appendInlineMarkdown(em, s.slice(i + 1, endEm));
          parent.appendChild(em);
          i = endEm + 1;
          continue;
        }
      }
      plain += ch;
      i += 1;
    }
    flush();
  }

  function renderCodeBlock(lang, codeText) {
    var box = el("div", "md-code");
    var head = el("div", "md-code-head");
    head.appendChild(el("span", null, lang || "code"));
    head.appendChild(copyButton(function () { return codeText; }, "Copy"));
    box.appendChild(head);
    var pre = el("pre");
    pre.appendChild(el("code", null, codeText));
    box.appendChild(pre);
    return box;
  }

  function splitTableRow(line) {
    var trimmed = line.trim();
    if (trimmed.charAt(0) === "|") { trimmed = trimmed.slice(1); }
    if (trimmed.charAt(trimmed.length - 1) === "|") { trimmed = trimmed.slice(0, -1); }
    return trimmed.split("|").map(function (c) { return c.trim(); });
  }

  function isTableSep(line) {
    return /^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$/.test(line);
  }

  function renderMarkdown(text) {
    var frag = document.createDocumentFragment();
    var norm = normalizeEol(String(text || ""));
    if (!norm) { return frag; }
    var lines = norm.split("\n");
    var i = 0, len = lines.length;
    var para = [];
    function flushPara() {
      if (!para.length) { return; }
      var p = el("p", "md-p");
      for (var k = 0; k < para.length; k += 1) {
        if (k > 0) { p.appendChild(el("br")); }
        appendInlineMarkdown(p, para[k]);
      }
      frag.appendChild(p);
      para = [];
    }
    while (i < len) {
      var line = lines[i];
      var fence = line.match(/^\s*```([A-Za-z0-9_+#.-]*)\s*$/);
      if (fence) {
        flushPara();
        var lang = fence[1] || "";
        var codeLines = [];
        i += 1;
        while (i < len && !/^\s*```\s*$/.test(lines[i])) {
          codeLines.push(lines[i]);
          i += 1;
        }
        if (i < len) { i += 1; }
        frag.appendChild(renderCodeBlock(lang, codeLines.join("\n")));
        continue;
      }
      if (/^\s*$/.test(line)) {
        flushPara();
        i += 1;
        continue;
      }
      if (/^\s*(?:---+|\*\*\*+|___+)\s*$/.test(line)) {
        flushPara();
        frag.appendChild(el("hr", "md-hr"));
        i += 1;
        continue;
      }
      if (line.indexOf("|") >= 0 && i + 1 < len && isTableSep(lines[i + 1])) {
        flushPara();
        var wrap = el("div", "md-table-wrap");
        var tbl = el("table", "md-table");
        var thead = el("thead");
        var htr = el("tr");
        var hcells = splitTableRow(line);
        var c;
        for (c = 0; c < hcells.length; c += 1) {
          var th = el("th");
          appendInlineMarkdown(th, hcells[c]);
          htr.appendChild(th);
        }
        thead.appendChild(htr);
        tbl.appendChild(thead);
        var tbody = el("tbody");
        i += 2;
        while (i < len && lines[i].indexOf("|") >= 0 && !/^\s*$/.test(lines[i])) {
          var rcells = splitTableRow(lines[i]);
          var tr = el("tr");
          for (c = 0; c < hcells.length; c += 1) {
            var td = el("td");
            appendInlineMarkdown(td, c < rcells.length ? rcells[c] : "");
            tr.appendChild(td);
          }
          tbody.appendChild(tr);
          i += 1;
        }
        tbl.appendChild(tbody);
        wrap.appendChild(tbl);
        frag.appendChild(wrap);
        continue;
      }
      var hm = line.match(/^(#{1,4})\s+(.+)$/);
      if (hm) {
        flushPara();
        var hd = el("div", "md-h md-h" + String(hm[1].length));
        appendInlineMarkdown(hd, hm[2]);
        frag.appendChild(hd);
        i += 1;
        continue;
      }
      if (/^>\s?/.test(line)) {
        flushPara();
        var bq = el("blockquote", "md-quote");
        var firstQ = true;
        while (i < len && /^>\s?/.test(lines[i])) {
          if (!firstQ) { bq.appendChild(el("br")); }
          appendInlineMarkdown(bq, lines[i].replace(/^>\s?/, ""));
          firstQ = false;
          i += 1;
        }
        frag.appendChild(bq);
        continue;
      }
      if (/^\s*[-*]\s+/.test(line)) {
        flushPara();
        var ul = el("ul", "md-list");
        while (i < len && /^\s*[-*]\s+/.test(lines[i])) {
          var li = el("li");
          appendInlineMarkdown(li, lines[i].replace(/^\s*[-*]\s+/, ""));
          ul.appendChild(li);
          i += 1;
        }
        frag.appendChild(ul);
        continue;
      }
      if (/^\s*\d+\.\s+/.test(line)) {
        flushPara();
        var ol = el("ol", "md-list");
        while (i < len && /^\s*\d+\.\s+/.test(lines[i])) {
          var oli = el("li");
          appendInlineMarkdown(oli, lines[i].replace(/^\s*\d+\.\s+/, ""));
          ol.appendChild(oli);
          i += 1;
        }
        frag.appendChild(ol);
        continue;
      }
      para.push(line);
      i += 1;
    }
    flushPara();
    return frag;
  }

  function renderMarkdownInto(node, text, withCaret, caretEl) {
    if (!node) { return; }
    clearNode(node);
    if (text) { node.appendChild(renderMarkdown(text)); }
    if (withCaret && caretEl) { node.appendChild(caretEl); }
  }

  /* ---------------------- export / import with path & secret scrubbing --------------- */
  function sanitizeExportText(text) {
    var s = redactKey(String(text || ""));
    s = s.replace(/(Authorization\s*:\s*Bearer\s+)[^\s"'`]+/gi, "$1(redacted)");
    s = s.replace(/\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}\b/g, "$1(redacted)");
    s = s.replace(/\b(?:sk|bline|ghp|gho|hf)_[A-Za-z0-9_-]{12,}\b/g, "(redacted)");
    s = s.replace(/\/(?:home|Users)\/[^/\s"'`]+(?:\/[^\s"'`]*)?/g, "<path>");
    s = s.replace(/[A-Za-z]:\\Users\\[^\\\s"'`]+(?:\\[^\s"'`]*)?/g, "<path>");
    return s;
  }

  function sanitizeChatForExport(chat) {
    var c = chat || currentChatObj();
    var msgs = Array.isArray(c.messages) ? c.messages : [];
    var outMsgs = [], i, m, rec;
    for (i = 0; i < msgs.length; i += 1) {
      m = msgs[i];
      if (!m || (m.role !== "user" && m.role !== "assistant")) { continue; }
      rec = {
        role: m.role,
        content: sanitizeExportText(m.content || ""),
        created_at: m.created_at || 0
      };
      if (m.role === "assistant" && typeof m.reasoning === "string" && m.reasoning) {
        rec.reasoning = sanitizeExportText(m.reasoning);
      }
      if (m.had_image || m.hadImage) { rec.had_image = true; }
      outMsgs.push(rec);
    }
    var params = c.params || {};
    return {
      title: sanitizeExportText(c.title || "Chat"),
      model: sanitizeExportText(c.model || state.model || ""),
      preset_id: c.preset_id || "default",
      system_prompt: sanitizeExportText(c.system_prompt || ""),
      params: {
        reasoning_effort: params.reasoning_effort || null,
        temperature: (typeof params.temperature === "number" && isFinite(params.temperature)) ? params.temperature : null,
        top_p: (typeof params.top_p === "number" && isFinite(params.top_p)) ? params.top_p : null,
        max_tokens: (typeof params.max_tokens === "number" && isFinite(params.max_tokens)) ? params.max_tokens : null
      },
      created_at: c.created_at || 0,
      updated_at: c.updated_at || 0,
      messages: outMsgs
    };
  }

  function exportChatMarkdown(chat) {
    var clean = sanitizeChatForExport(chat);
    var lines = ["# " + (clean.title || "Chat"), ""];
    var meta = [];
    if (clean.model) { meta.push("Model: " + clean.model); }
    if (clean.preset_id && clean.preset_id !== "default") { meta.push("Preset: " + clean.preset_id); }
    if (meta.length) {
      lines.push("_" + meta.join(" | ") + "_");
      lines.push("");
    }
    if (clean.system_prompt) {
      lines.push("## System Prompt");
      lines.push("");
      lines.push(clean.system_prompt);
      lines.push("");
    }
    var i, m;
    for (i = 0; i < clean.messages.length; i += 1) {
      m = clean.messages[i];
      lines.push("## " + (m.role === "user" ? "You" : "Assistant"));
      lines.push("");
      if (m.reasoning) {
        lines.push("<details><summary>Thinking</summary>");
        lines.push("");
        lines.push(m.reasoning);
        lines.push("");
        lines.push("</details>");
        lines.push("");
      }
      lines.push(m.content);
      lines.push("");
    }
    return lines.join("\n").replace(/\s+$/, "") + "\n";
  }

  function exportChatsJson(chats) {
    var list = Array.isArray(chats) ? chats : [chats];
    var cleaned = [], i;
    for (i = 0; i < list.length; i += 1) {
      if (list[i]) { cleaned.push(sanitizeChatForExport(list[i])); }
    }
    return JSON.stringify({
      format: "bline-chat-export",
      schema_version: 1,
      exported_at: new Date().toISOString(),
      chats: cleaned
    }, null, 2) + "\n";
  }

  function slugFilename(title, ext) {
    var slug = String(title || "bline-chat").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40) || "bline-chat";
    return slug + "." + ext;
  }

  function clampNum(v, lo, hi, strictLo, isInt) {
    if (v === null || v === undefined || v === "") { return null; }
    var n = Number(v);
    if (!isFinite(n)) { return null; }
    if ((strictLo && n <= lo) || (!strictLo && n < lo) || n > hi) { return null; }
    return isInt ? Math.floor(n) : Math.round(n * 10000) / 10000;
  }

  function parseImportJson(rawText) {
    var text = String(rawText || "");
    if (!text.trim()) { throw new Error("Import file is empty."); }
    if (text.length > MAX_IMPORT_BYTES) { throw new Error("Import file exceeds 4 MiB limit."); }
    var parsed;
    try { parsed = JSON.parse(text); } catch (err) { throw new Error("Import file is not valid JSON."); }
    if (!parsed || typeof parsed !== "object") { throw new Error("Import JSON must be an object."); }

    var items;
    if (Array.isArray(parsed.chats)) {
      items = parsed.chats;
    } else if (Array.isArray(parsed.messages)) {
      items = [parsed];
    } else {
      throw new Error("Expected a B-Line chat export ({chats: [...]}) or a single chat object.");
    }
    if (!items.length) { throw new Error("No conversations found in import file."); }
    if (items.length > MAX_IMPORT_CHATS) { items = items.slice(0, MAX_IMPORT_CHATS); }

    var out = [], i, raw, msgs, cleanMsgs, j, m, p;
    for (i = 0; i < items.length; i += 1) {
      raw = items[i];
      if (!raw || typeof raw !== "object" || Array.isArray(raw)) { continue; }
      msgs = Array.isArray(raw.messages) ? raw.messages : (Array.isArray(raw.turns) ? raw.turns : []);
      cleanMsgs = [];
      for (j = 0; j < msgs.length && cleanMsgs.length < MAX_HISTORY; j += 1) {
        m = msgs[j];
        if (!m || typeof m !== "object") { continue; }
        if (m.role !== "user" && m.role !== "assistant") { continue; }
        var cm = {
          id: "m-" + String(cleanMsgs.length + 1),
          role: m.role,
          content: String(m.content || "").slice(0, 262144),
          created_at: (typeof m.created_at === "number" && isFinite(m.created_at)) ? m.created_at : (Date.now() / 1000)
        };
        if (m.role === "assistant" && typeof m.reasoning === "string" && m.reasoning) {
          cm.reasoning = m.reasoning.slice(0, 262144);
        }
        if (m.had_image === true || m.hadImage === true) { cm.had_image = true; }
        cleanMsgs.push(cm);
      }
      p = (raw.params && typeof raw.params === "object") ? raw.params : {};
      var eff = (typeof p.reasoning_effort === "string" && /^(?:off|on|low|medium|high|xhigh)$/.test(p.reasoning_effort))
        ? p.reasoning_effort : null;
      var pid = (typeof raw.preset_id === "string" && /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(raw.preset_id))
        ? raw.preset_id : "default";
      out.push({
        title: String(raw.title || "Imported chat").replace(/[\r\n\t]+/g, " ").trim().slice(0, MAX_TITLE_LEN) || "Imported chat",
        model: String(raw.model || state.model || "").slice(0, 160),
        preset_id: pid,
        system_prompt: String(raw.system_prompt || "").slice(0, MAX_SYSTEM_PROMPT_LEN),
        params: {
          reasoning_effort: eff,
          temperature: clampNum(p.temperature, 0, 2, false, false),
          top_p: clampNum(p.top_p, 0, 1, true, false),
          max_tokens: clampNum(p.max_tokens, 1, 1048576, false, true)
        },
        messages: cleanMsgs
      });
    }
    if (!out.length) { throw new Error("No valid conversations found in import file."); }
    return out;
  }

  function importChatsFromText(rawText) {
    var chats;
    try {
      chats = parseImportJson(rawText);
    } catch (err) {
      setMsg($("chat-msg"), err.message || "Import failed.", "bad");
      return Promise.reject(err);
    }
    var imported = [];
    var chain = Promise.resolve();
    chats.forEach(function (item) {
      chain = chain.then(function () {
        return storeCreateChat(item).then(function (saved) { imported.push(saved); });
      });
    });
    return chain.then(function () {
      return refreshSidebar().then(function () {
        if (imported.length > 0) {
          openChatObject(imported[0]);
        }
        setMsg($("chat-msg"), "Imported " + imported.length + (imported.length === 1 ? " conversation." : " conversations."), "ok");
        return imported;
      });
    }).catch(function (err) {
      setMsg($("chat-msg"), "Import failed: " + (err && err.message ? err.message : String(err)), "bad");
      throw err;
    });
  }

  /* ---------------------- presets, system prompts & sampling ------------------------- */
  function allPresets() {
    return chatState.builtins.concat(chatState.presets);
  }

  function findPreset(id) {
    var list = allPresets(), i;
    for (i = 0; i < list.length; i += 1) {
      if (list[i].id === id) { return list[i]; }
    }
    return null;
  }

  function readSamplingInputs() {
    var tEl = $("param-temperature");
    var pEl = $("param-top-p");
    var mEl = $("param-max-tokens");
    var effEl = $("effort-select");
    return {
      reasoning_effort: (effEl && effEl.value) ? effEl.value : null,
      temperature: tEl ? clampNum(tEl.value.trim(), 0, 2, false, false) : null,
      top_p: pEl ? clampNum(pEl.value.trim(), 0, 1, true, false) : null,
      max_tokens: mEl ? clampNum(mEl.value.trim(), 1, 1048576, false, true) : null
    };
  }

  function syncSettingsUI() {
    var chat = currentChatObj();
    var pSel = $("preset-select");
    if (pSel) {
      clearNode(pSel);
      var g1 = el("optgroup");
      g1.setAttribute("label", "Built-in presets");
      var i, p, opt;
      for (i = 0; i < chatState.builtins.length; i += 1) {
        p = chatState.builtins[i];
        opt = el("option", null, p.name);
        opt.value = p.id;
        g1.appendChild(opt);
      }
      pSel.appendChild(g1);
      if (chatState.presets.length) {
        var g2 = el("optgroup");
        g2.setAttribute("label", "Saved presets");
        for (i = 0; i < chatState.presets.length; i += 1) {
          p = chatState.presets[i];
          opt = el("option", null, p.name);
          opt.value = p.id;
          g2.appendChild(opt);
        }
        pSel.appendChild(g2);
      }
      pSel.value = findPreset(chat.preset_id) ? chat.preset_id : "default";
    }
    var spEl = $("system-prompt-input");
    if (spEl && spEl.value !== (chat.system_prompt || "")) {
      spEl.value = chat.system_prompt || "";
    }
    var params = chat.params || {};
    if ($("param-temperature")) {
      $("param-temperature").value = (params.temperature !== null && params.temperature !== undefined) ? String(params.temperature) : "";
    }
    if ($("param-top-p")) {
      $("param-top-p").value = (params.top_p !== null && params.top_p !== undefined) ? String(params.top_p) : "";
    }
    if ($("param-max-tokens")) {
      $("param-max-tokens").value = (params.max_tokens !== null && params.max_tokens !== undefined) ? String(params.max_tokens) : "";
    }
    var delBtn = $("delete-preset-btn");
    var curPreset = findPreset(chat.preset_id);
    if (delBtn) {
      delBtn.disabled = !(curPreset && !curPreset.builtin);
    }
    var toggleBtn = $("chat-settings-btn");
    if (toggleBtn) {
      var label = "Prompt & settings";
      if (curPreset && curPreset.id !== "default") {
        label = "Preset: " + curPreset.name;
      } else if (chat.system_prompt && chat.system_prompt.trim()) {
        label = "Prompt: Custom";
      }
      setText(toggleBtn, label);
      toggleBtn.setAttribute("aria-expanded", chatState.settingsOpen ? "true" : "false");
    }
    setHidden($("chat-settings-panel"), !chatState.settingsOpen);
    updateContextMeter();
  }

  function applyPreset(presetId) {
    var preset = findPreset(presetId) || findPreset("default");
    if (!preset) { return; }
    var chat = currentChatObj();
    chat.preset_id = preset.id;
    chat.system_prompt = preset.system_prompt || "";
    chat.params = {
      reasoning_effort: preset.reasoning_effort || (chat.params && chat.params.reasoning_effort) || null,
      temperature: preset.temperature !== undefined ? preset.temperature : null,
      top_p: preset.top_p !== undefined ? preset.top_p : null,
      max_tokens: preset.max_tokens !== undefined ? preset.max_tokens : null
    };
    if (preset.reasoning_effort && $("effort-select")) {
      var spec = effortsForModel(state.model);
      if (spec.levels.indexOf(preset.reasoning_effort) >= 0) {
        $("effort-select").value = preset.reasoning_effort;
      }
    }
    syncSettingsUI();
    persistActiveChatMeta();
  }

  function saveCustomPreset(name) {
    var clean = String(name || "").replace(/[\r\n\t]+/g, " ").trim().slice(0, MAX_PRESET_NAME_LEN);
    if (!clean) {
      setMsg($("chat-msg"), "Enter a preset name first.", "warn");
      return Promise.resolve(null);
    }
    var chat = currentChatObj();
    var params = readSamplingInputs();
    var sysText = $("system-prompt-input") ? $("system-prompt-input").value : (chat.system_prompt || "");
    var existingIdx = -1, i;
    for (i = 0; i < chatState.presets.length; i += 1) {
      if (chatState.presets[i].name.toLowerCase() === clean.toLowerCase()) { existingIdx = i; break; }
    }
    var rec = {
      id: existingIdx >= 0 ? chatState.presets[existingIdx].id : makeSafeId("p"),
      name: clean,
      builtin: false,
      system_prompt: sysText.slice(0, MAX_SYSTEM_PROMPT_LEN),
      temperature: params.temperature,
      top_p: params.top_p,
      max_tokens: params.max_tokens,
      reasoning_effort: params.reasoning_effort
    };
    var next = chatState.presets.slice();
    if (existingIdx >= 0) { next[existingIdx] = rec; } else { next.push(rec); }
    return storeSavePresets(next).then(function () {
      chat.preset_id = rec.id;
      chat.system_prompt = rec.system_prompt;
      chat.params = {
        reasoning_effort: rec.reasoning_effort,
        temperature: rec.temperature,
        top_p: rec.top_p,
        max_tokens: rec.max_tokens
      };
      setHidden($("preset-save-row"), true);
      if ($("preset-name-input")) { $("preset-name-input").value = ""; }
      syncSettingsUI();
      persistActiveChatMeta();
      setMsg($("chat-msg"), "Saved preset \"" + rec.name + "\".", "ok");
      return rec;
    }).catch(function (err) {
      setMsg($("chat-msg"), "Could not save preset: " + (err && err.message ? err.message : String(err)), "bad");
      return null;
    });
  }

  function deleteCustomPreset(id) {
    var targetId = id || currentChatObj().preset_id;
    var found = findPreset(targetId);
    if (!found || found.builtin) {
      setMsg($("chat-msg"), "Built-in presets cannot be deleted.", "warn");
      return Promise.resolve(false);
    }
    var next = chatState.presets.filter(function (p) { return p.id !== targetId; });
    return storeSavePresets(next).then(function () {
      var chat = currentChatObj();
      if (chat.preset_id === targetId) { chat.preset_id = "default"; }
      syncSettingsUI();
      persistActiveChatMeta();
      setMsg($("chat-msg"), "Deleted preset \"" + found.name + "\".", "ok");
      return true;
    }).catch(function (err) {
      setMsg($("chat-msg"), "Could not delete preset: " + (err && err.message ? err.message : String(err)), "bad");
      return false;
    });
  }

  function onSettingsInputChanged() {
    var chat = currentChatObj();
    var spEl = $("system-prompt-input");
    if (spEl) { chat.system_prompt = spEl.value.slice(0, MAX_SYSTEM_PROMPT_LEN); }
    chat.params = readSamplingInputs();
    syncSettingsUI();
    persistActiveChatMeta();
  }

  function persistActiveChatMeta() {
    if (!chatState.activeChat || !chatState.activeChat.id || state.streaming) { return Promise.resolve(null); }
    return storePutChat(chatState.activeChat).then(function (saved) {
      chatState.activeChat = saved;
      updateHeaderTitle();
      return refreshSidebar();
    }).catch(function (err) {
      if (err && err.status === 409 && err.current) {
        openChatObject(err.current);
        setMsg($("chat-msg"), err.message, "warn");
      }
      return null;
    });
  }

  /* --------------------------------- context meter ----------------------------------- */
  function estimateTokens(chat) {
    var chars = String(chat.system_prompt || "").length;
    var msgs = Array.isArray(chat.messages) ? chat.messages : [];
    var i;
    for (i = 0; i < msgs.length; i += 1) {
      if (msgs[i] && typeof msgs[i].content === "string") { chars += msgs[i].content.length + 12; }
    }
    return chars > 0 ? Math.max(1, Math.ceil(chars / 4)) : 0;
  }

  function computeContextMeter() {
    var chat = currentChatObj();
    var maxLen = maxModelLenForModel(state.model);
    var used = null, estimated = false;
    var msgs = Array.isArray(chat.messages) ? chat.messages : [];
    var lastMsg = msgs.length ? msgs[msgs.length - 1] : null;
    if (chatState.lastUsage && typeof chatState.lastUsage.prompt_tokens === "number") {
      used = chatState.lastUsage.prompt_tokens + (typeof chatState.lastUsage.completion_tokens === "number" ? chatState.lastUsage.completion_tokens : 0);
    } else if (lastMsg && lastMsg.usage && typeof lastMsg.usage.prompt_tokens === "number") {
      used = lastMsg.usage.prompt_tokens + (typeof lastMsg.usage.completion_tokens === "number" ? lastMsg.usage.completion_tokens : 0);
    } else {
      used = estimateTokens(chat);
      estimated = used > 0;
    }
    var frac = (maxLen && used !== null) ? Math.min(1, used / maxLen) : null;
    return { used: used || 0, maxLen: maxLen, frac: frac, estimated: estimated };
  }

  function updateContextMeter() {
    var wrap = $("ctx-meter");
    var lbl = $("ctx-meter-label");
    var fill = $("ctx-meter-fill");
    var bar = $("ctx-meter-bar");
    if (!wrap || !lbl) { return; }
    var m = computeContextMeter();
    var prefix = m.estimated ? "~" : "";
    if (m.maxLen) {
      var pctVal = (m.frac * 100);
      setText(lbl, "Context " + prefix + groupDigits(m.used, 0) + " / " + groupDigits(m.maxLen, 0) +
        " (" + (pctVal < 1 && pctVal > 0 ? pctVal.toFixed(1) : Math.round(pctVal)) + "%)");
      if (bar) { setHidden(bar, false); }
      if (fill) {
        fill.style.width = Math.max(0, Math.min(100, m.frac * 100)).toFixed(1) + "%";
        fill.className = m.frac >= 0.9 ? "full" : (m.frac >= 0.75 ? "hot" : "");
      }
    } else {
      setText(lbl, m.used > 0 ? ("Context " + prefix + groupDigits(m.used, 0) + " tok") : "Context ready");
      if (bar) { setHidden(bar, true); }
    }
  }

  /* --------------------------------- sidebar & header -------------------------------- */
  function formatRelTime(epochSec) {
    if (!epochSec) { return ""; }
    var diff = Math.max(0, Math.floor(Date.now() / 1000 - epochSec));
    if (diff < 60) { return "just now"; }
    if (diff < 3600) { return String(Math.floor(diff / 60)) + "m ago"; }
    if (diff < 86400) { return String(Math.floor(diff / 3600)) + "h ago"; }
    if (diff < 604800) { return String(Math.floor(diff / 86400)) + "d ago"; }
    return new Date(epochSec * 1000).toISOString().slice(0, 10);
  }

  function updateStorageBadge() {
    var b = $("chat-storage-badge");
    if (!b) { return; }
    if (chatState.storageMode === "disk") {
      setText(b, "Local disk");
      b.className = "chip on";
      b.setAttribute("title", "Conversations saved privately under $BLINE_HOME/chats/ (loopback)");
    } else {
      setText(b, "Browser only");
      b.className = "chip live";
      b.setAttribute("title", "Conversations stay in this browser's IndexedDB so teammates never share chats");
    }
  }

  function updateHeaderTitle() {
    var t = $("chat-title-text");
    var chat = currentChatObj();
    if (t) { setText(t, chat.title || "New chat"); }
  }

  function syncSidebarVisibility() {
    var shell = $("chat-shell");
    var btn = $("sidebar-toggle-btn");
    if (shell) {
      shell.className = "chat-shell" + (chatState.sidebarCollapsed ? " sidebar-collapsed" : "");
    }
    if (btn) {
      btn.setAttribute("aria-expanded", chatState.sidebarCollapsed ? "false" : "true");
    }
  }

  function renderSidebar() {
    updateStorageBadge();
    var list = $("chat-list");
    if (!list) { return; }
    clearNode(list);
    var activeId = chatState.activeChat ? chatState.activeChat.id : "";
    var chats = chatState.chats || [];

    if (!chats.length) {
      list.appendChild(el("div", "chat-empty-list",
        chatState.searchQuery ? "No matching conversations." : "No saved chats yet."));
      return;
    }

    var i, c;
    for (i = 0; i < chats.length; i += 1) {
      c = chats[i];
      (function (item) {
        var row = el("div", "chat-item" + (item.id === activeId ? " active" : ""));
        row.setAttribute("role", "listitem");
        row.setAttribute("data-chat-id", item.id);

        if (chatState.renamingId === item.id) {
          var editWrap = el("div", "chat-item-edit");
          var inp = el("input", "chat-rename-input");
          inp.type = "text";
          inp.value = item.title || "";
          inp.setAttribute("aria-label", "New chat title");
          inp.setAttribute("maxlength", String(MAX_TITLE_LEN));
          editWrap.appendChild(inp);
          var act = el("div", "chat-item-actions");
          var saveBtn = el("button", "tiny primary", "Save");
          saveBtn.type = "button";
          saveBtn.addEventListener("click", function () { renameChat(item.id, inp.value); });
          var cancelBtn = el("button", "tiny ghost", "Cancel");
          cancelBtn.type = "button";
          cancelBtn.addEventListener("click", function () { chatState.renamingId = null; renderSidebar(); });
          inp.addEventListener("keydown", function (ev) {
            if (ev.key === "Enter") { ev.preventDefault(); renameChat(item.id, inp.value); }
            else if (ev.key === "Escape") { chatState.renamingId = null; renderSidebar(); }
          });
          act.appendChild(saveBtn);
          act.appendChild(cancelBtn);
          editWrap.appendChild(act);
          row.appendChild(editWrap);
          list.appendChild(row);
          setTimeout(function () { inp.focus(); }, 0);
          return;
        }

        var mainBtn = el("button", "chat-item-main");
        mainBtn.type = "button";
        mainBtn.appendChild(el("span", "chat-item-title", item.title || "New chat"));
        var subText = (item.match_snippet && chatState.searchQuery)
          ? item.match_snippet
          : (String(item.message_count || 0) + " msg \u00b7 " + formatRelTime(item.updated_at));
        mainBtn.appendChild(el("span", "chat-item-meta", subText));
        mainBtn.addEventListener("click", function () { selectSavedChat(item.id); });
        row.appendChild(mainBtn);

        var actions = el("div", "chat-item-actions");
        if (chatState.confirmDeleteId === item.id) {
          var yes = el("button", "tiny danger", "Confirm");
          yes.type = "button";
          yes.addEventListener("click", function (ev) {
            ev.stopPropagation();
            deleteChat(item.id);
          });
          var no = el("button", "tiny ghost", "Cancel");
          no.type = "button";
          no.addEventListener("click", function (ev) {
            ev.stopPropagation();
            chatState.confirmDeleteId = null;
            renderSidebar();
          });
          actions.appendChild(yes);
          actions.appendChild(no);
        } else {
          var ren = el("button", "tiny ghost", "Rename");
          ren.type = "button";
          ren.setAttribute("aria-label", "Rename " + (item.title || "chat"));
          ren.addEventListener("click", function (ev) {
            ev.stopPropagation();
            chatState.confirmDeleteId = null;
            chatState.renamingId = item.id;
            renderSidebar();
          });
          var del = el("button", "tiny ghost danger", "Del");
          del.type = "button";
          del.setAttribute("aria-label", "Delete " + (item.title || "chat"));
          del.addEventListener("click", function (ev) {
            ev.stopPropagation();
            chatState.renamingId = null;
            chatState.confirmDeleteId = item.id;
            renderSidebar();
          });
          actions.appendChild(ren);
          actions.appendChild(del);
        }
        row.appendChild(actions);
        list.appendChild(row);
      }(c));
    }
  }

  function refreshSidebar() {
    return storeListChats(chatState.searchQuery).then(function (chats) {
      chatState.chats = Array.isArray(chats) ? chats : [];
      renderSidebar();
      return chatState.chats;
    });
  }

  function renameChat(id, newTitle) {
    var clean = String(newTitle || "").replace(/[\r\n\t]+/g, " ").trim().slice(0, MAX_TITLE_LEN);
    chatState.renamingId = null;
    if (!clean) { renderSidebar(); return Promise.resolve(null); }
    var loadP = (chatState.activeChat && chatState.activeChat.id === id)
      ? Promise.resolve(chatState.activeChat)
      : storeGetChat(id);
    return loadP.then(function (doc) {
      if (!doc) { renderSidebar(); return null; }
      doc.title = clean;
      return storePutChat(doc).then(function (saved) {
        if (chatState.activeChat && chatState.activeChat.id === id) {
          chatState.activeChat = saved;
          updateHeaderTitle();
        }
        return refreshSidebar().then(function () { return saved; });
      });
    }).catch(function (err) {
      if (err && err.status === 409 && err.current) {
        if (chatState.activeChat && chatState.activeChat.id === id) { openChatObject(err.current); }
        setMsg($("chat-msg"), err.message, "warn");
      } else {
        setMsg($("chat-msg"), "Rename failed: " + (err && err.message ? err.message : String(err)), "bad");
      }
      renderSidebar();
      return null;
    });
  }

  function deleteChat(id) {
    chatState.confirmDeleteId = null;
    return storeDeleteChat(id).then(function () {
      if (chatState.activeChat && chatState.activeChat.id === id) {
        newChat();
      }
      return refreshSidebar();
    });
  }

  function searchChats(query) {
    chatState.searchQuery = String(query || "").trim().slice(0, 200);
    setHidden($("chat-search-clear"), !chatState.searchQuery);
    return refreshSidebar();
  }

  /* ------------------------------ message rendering ---------------------------------- */
  function renderWelcome() {
    var log = $("chat-log");
    if (!log) { return; }
    clearNode(log);
    var box = el("div", "chat-welcome card");
    box.appendChild(el("h3", null, "B-Line Local Chat"));
    var ml = maxModelLenForModel(state.model);
    var sub = "Model: " + (state.model || "none") +
      (ml ? (" \u00b7 " + groupDigits(ml, 0) + " token context") : "") +
      " \u00b7 " + (chatState.storageMode === "disk" ? "Saved on local disk" : "Browser-local IndexedDB");
    box.appendChild(el("p", "muted", sub));
    var starters = el("div", "chat-starters");
    var i;
    for (i = 0; i < STARTER_PROMPTS.length; i += 1) {
      (function (txt) {
        var b = el("button", "tiny ghost starter-chip", txt);
        b.type = "button";
        b.addEventListener("click", function () {
          var inp = $("prompt-input");
          if (inp) { inp.value = txt; inp.focus(); }
        });
        starters.appendChild(b);
      }(STARTER_PROMPTS[i]));
    }
    box.appendChild(starters);
    log.appendChild(box);
  }

  function beginAssistantTurn() {
    var art = el("article", "msg assistant");
    var det = el("details", "reasoning");
    det.setAttribute("hidden", "");
    var sum = el("summary", null, "Thinking... (0s)");
    det.appendChild(sum);
    var reason = el("div", "reason-body");
    det.appendChild(reason);

    var body = el("div", "msg-body");
    var caret = el("span", "caret");
    body.appendChild(caret);

    var tools = el("div", "msg-tools");
    tools.setAttribute("hidden", "");
    var stats = el("span", "turn-stats");
    tools.appendChild(stats);

    art.appendChild(det);
    art.appendChild(body);
    art.appendChild(tools);
    $("chat-log").appendChild(art);

    return {
      root: art, details: det, summary: sum, reason: reason, body: body,
      caret: caret,
      tools: tools, stats: stats,
      reasoning: "", content: "", usage: null, finish: "",
      t0: (performance && performance.now ? performance.now() : Date.now()),
      tFirstToken: 0,
      tFirst: 0,
      tThinkStart: 0,
      tThinkEnd: 0,
      tThinkDone: false,
      thinkSecs: 0,
      mdRaf: 0
    };
  }

  function turnSeconds(turn) {
    var now = (performance && performance.now ? performance.now() : Date.now());
    return Math.max(0, (now - turn.t0) / 1000);
  }

  function scheduleTurnRender(turn) {
    if (turn.mdRaf) { return; }
    if (typeof window.requestAnimationFrame === "function") {
      turn.mdRaf = window.requestAnimationFrame(function () {
        turn.mdRaf = 0;
        renderMarkdownInto(turn.body, turn.content, true, turn.caret);
      });
    } else {
      renderMarkdownInto(turn.body, turn.content, true, turn.caret);
    }
  }

  function appendReasoning(turn, text) {
    if (!text) { return; }
    var now = turnSeconds(turn);
    if (!turn.tFirstToken) { turn.tFirstToken = now; }
    if (turn.reasoning === "") {
      turn.tThinkStart = now;
      setHidden(turn.details, false);
    }
    turn.tThinkEnd = now;
    turn.reasoning += text;
    turn.reason.textContent = turn.reasoning;
    setText(turn.summary, "Thinking... (" + Math.max(0, Math.floor(now - turn.tThinkStart)) + "s)");
  }

  function appendContent(turn, text) {
    if (!text) { return; }
    var now = turnSeconds(turn);
    if (!turn.tFirstToken) { turn.tFirstToken = now; }
    if (turn.content === "" && !turn.tFirst) {
      turn.tFirst = now;
      if (turn.reasoning && !turn.tThinkDone) {
        turn.tThinkDone = true;
        turn.tThinkEnd = now;
        turn.thinkSecs = Math.max(0, turn.tThinkEnd - turn.tThinkStart);
        setText(turn.summary, "Thought for " + num(turn.thinkSecs, 1) + "s");
      }
    }
    turn.content += text;
    scheduleTurnRender(turn);
  }

  function makeRegenerateButton() {
    var b = el("button", "tiny ghost", "Regenerate");
    b.type = "button";
    b.addEventListener("click", regenerateLast);
    return b;
  }

  function finishAssistantTurn(turn, aborted, errorMsg) {
    if (turn.mdRaf && typeof window.cancelAnimationFrame === "function") {
      window.cancelAnimationFrame(turn.mdRaf);
      turn.mdRaf = 0;
    }
    renderMarkdownInto(turn.body, turn.content, false, null);
    if (turn.reasoning) {
      var thinkEnd = turn.tThinkDone ? turn.tThinkEnd : (turn.tThinkEnd || turnSeconds(turn));
      turn.thinkSecs = Math.max(0, thinkEnd - (turn.tThinkStart || 0));
      setText(turn.summary, "Thought for " + num(turn.thinkSecs, 1) + "s");
      setHidden(turn.details, false);
    } else {
      setHidden(turn.details, true);
    }
    setHidden(turn.tools, false);

    var secs = Math.max(turnSeconds(turn), 1e-6);
    var gen = (turn.usage && typeof turn.usage.completion_tokens === "number")
      ? turn.usage.completion_tokens : null;
    var prompt = (turn.usage && typeof turn.usage.prompt_tokens === "number")
      ? turn.usage.prompt_tokens : null;
    var decodeSecs = (turn.tFirstToken > 0 && secs > turn.tFirstToken) ? (secs - turn.tFirstToken) : secs;
    var tps = gen !== null ? (gen / Math.max(decodeSecs, 1e-6)) : null;
    var bits = [];
    bits.push("prompt " + (prompt !== null ? prompt : "n/a"));
    bits.push("completion " + (gen !== null ? gen : turn.content.length));
    bits.push(num(tps, 1) + " tok/s");
    if (turn.tFirstToken > 0) { bits.push("TTFT " + num(turn.tFirstToken, 2) + "s"); }
    bits.push(num(secs, 1) + "s");
    if (turn.finish) { bits.push("finish: " + turn.finish); }
    if (aborted) { bits.push("stopped by user"); }
    turn.stats.textContent = bits.join(" \u00b7 ");

    if (errorMsg) {
      var err = el("div", "err-line", errorMsg);
      turn.tools.parentNode.insertBefore(err, turn.tools.nextSibling);
    }
    if (turn.reasoning) {
      turn.tools.appendChild(copyButton(function () { return turn.reasoning; }, "Copy thinking"));
    }
    turn.tools.appendChild(copyButton(function () { return turn.content; }, "Copy reply"));
    turn.tools.appendChild(makeRegenerateButton());
  }

  function renderSavedAssistantTurn(saved, isLast) {
    var art = el("article", "msg assistant");
    var reasoning = typeof saved.reasoning === "string" ? saved.reasoning : "";
    var content = typeof saved.content === "string" ? saved.content : "";
    var det = el("details", "reasoning");
    var thinkSecs = (typeof saved.think_secs === "number" && isFinite(saved.think_secs))
      ? saved.think_secs
      : ((typeof saved.thinkSecs === "number" && isFinite(saved.thinkSecs)) ? saved.thinkSecs : null);
    if (reasoning) {
      var label = thinkSecs !== null ? ("Thought for " + num(thinkSecs, 1) + "s") : "Thinking";
      det.appendChild(el("summary", null, label));
      det.appendChild(el("div", "reason-body", reasoning));
    } else {
      det.setAttribute("hidden", "");
    }
    art.appendChild(det);

    var body = el("div", "msg-body");
    renderMarkdownInto(body, content, false, null);
    art.appendChild(body);

    var tools = el("div", "msg-tools");
    if (saved.stats) { tools.appendChild(el("span", "turn-stats", saved.stats)); }
    if (reasoning) {
      tools.appendChild(copyButton(function () { return reasoning; }, "Copy thinking"));
    }
    tools.appendChild(copyButton(function () { return content; }, "Copy reply"));
    if (isLast) { tools.appendChild(makeRegenerateButton()); }
    art.appendChild(tools);
    $("chat-log").appendChild(art);
  }

  function renderUserMsg(text, imageUrl, hadImage) {
    var art = el("article", "msg user");
    art.appendChild(el("div", "msg-role", "you"));
    var shown = text || (hadImage ? "[image attached]" : "");
    art.appendChild(el("div", "msg-body", shown));
    if (imageUrl) {
      var img = el("img", "msg-img");
      img.setAttribute("src", imageUrl);
      img.setAttribute("alt", "Attached image");
      art.appendChild(img);
    } else if (hadImage && text) {
      art.appendChild(el("div", "turn-stats", "[image was attached in this turn]"));
    }
    var tools = el("div", "msg-tools");
    tools.appendChild(copyButton(function () { return text || ""; }, "Copy"));
    art.appendChild(tools);
    $("chat-log").appendChild(art);
  }

  function renderActiveChatLog() {
    var chat = currentChatObj();
    var msgs = Array.isArray(chat.messages) ? chat.messages : [];
    state.history = [];
    chatState.lastUsage = null;
    if (!msgs.length) {
      renderWelcome();
      updateContextMeter();
      return;
    }
    clearNode($("chat-log"));
    var i, t;
    for (i = 0; i < msgs.length; i += 1) {
      t = msgs[i];
      if (!t || typeof t !== "object") { continue; }
      if (t.role === "user") {
        var uText = typeof t.content === "string" ? t.content : "";
        renderUserMsg(uText, null, !!(t.had_image || t.hadImage));
        if (uText) { state.history.push({ role: "user", content: uText }); }
      } else if (t.role === "assistant") {
        var aText = typeof t.content === "string" ? t.content : "";
        renderSavedAssistantTurn(t, i === msgs.length - 1);
        state.history.push({ role: "assistant", content: aText });
        if (t.usage) { chatState.lastUsage = t.usage; }
      }
    }
    updateContextMeter();
  }

  function openChatObject(doc) {
    chatState.activeChat = doc;
    if (doc.model && Core.models.indexOfId(doc.model) >= 0) {
      state.model = doc.model;
      if ($("model-select")) { $("model-select").value = doc.model; }
      syncModelControls();
    }
    if (doc.params && doc.params.reasoning_effort && $("effort-select")) {
      var spec = effortsForModel(state.model);
      if (spec.levels.indexOf(doc.params.reasoning_effort) >= 0) {
        $("effort-select").value = doc.params.reasoning_effort;
      }
    }
    updateHeaderTitle();
    syncSettingsUI();
    renderActiveChatLog();
    renderSidebar();
  }

  /* ------------------------------ image attachment ----------------------------------- */
  function clearPendingImage() {
    state.pendingImage = null;
    var prev = $("attach-preview");
    if (prev) {
      clearNode(prev);
      setHidden(prev, true);
    }
    var fileIn = $("image-input");
    if (fileIn) { fileIn.value = ""; }
  }

  function setPendingImage(name, dataUrl) {
    state.pendingImage = { name: name, dataUrl: dataUrl };
    var prev = $("attach-preview");
    if (!prev) { return; }
    clearNode(prev);
    var img = el("img", "attach-thumb");
    img.setAttribute("src", dataUrl);
    img.setAttribute("alt", name || "Attached image");
    prev.appendChild(img);
    prev.appendChild(el("span", null, name || "image"));
    var rm = el("button", "tiny ghost", "Remove");
    rm.type = "button";
    rm.addEventListener("click", clearPendingImage);
    prev.appendChild(rm);
    setHidden(prev, false);
  }

  function syncModelControls() {
    var sel = $("effort-select");
    var spec = effortsForModel(state.model);
    if (sel) {
      var prev = sel.value;
      clearNode(sel);
      var i, opt;
      for (i = 0; i < spec.levels.length; i += 1) {
        opt = el("option", null, spec.levels[i]);
        opt.value = spec.levels[i];
        sel.appendChild(opt);
      }
      sel.value = spec.levels.indexOf(prev) >= 0 ? prev : spec.def;
    }
    var canVision = modelSupportsVision(state.model);
    setHidden($("attach-btn"), !canVision);
    if (!canVision && state.pendingImage) {
      clearPendingImage();
    }
    updateContextMeter();
  }

  /* ------------------------------ chat lifecycle actions ----------------------------- */
  function newChat() {
    stopStream(true);
    clearPendingImage();
    chatState.activeChat = null;
    chatState.lastUsage = null;
    chatState.draft = makeEmptyChat(state.model);
    state.history = [];
    setMsg($("chat-msg"), "", null);
    updateHeaderTitle();
    syncSettingsUI();
    renderWelcome();
    renderSidebar();
    var input = $("prompt-input");
    if (input) { input.focus(); }
  }

  function clearChatHistory() {
    stopStream(true);
    clearPendingImage();
    chatState.confirmClearAll = false;
    return storeClearChats().then(function () {
      chatState.chats = [];
      chatState.activeChat = null;
      chatState.lastUsage = null;
      chatState.draft = makeEmptyChat(state.model);
      state.history = [];
      updateHeaderTitle();
      syncSettingsUI();
      renderWelcome();
      renderSidebar();
      setMsg($("chat-msg"), chatState.storageMode === "disk"
        ? "All saved conversations cleared from disk."
        : "Chat history cleared from this browser.", "ok");
    });
  }

  function selectSavedChat(id) {
    stopStream(true);
    clearPendingImage();
    setMsg($("chat-msg"), "", null);
    if (!id) {
      newChat();
      return Promise.resolve(null);
    }
    return storeGetChat(id).then(function (doc) {
      if (!doc) {
        setMsg($("chat-msg"), "Could not load that conversation.", "warn");
        return null;
      }
      openChatObject(doc);
      return doc;
    });
  }

  function updateComposerHint() {
    var enterSends = !!($("enter-send-chk") && $("enter-send-chk").checked);
    var hint = $("composer-hint");
    var ta = $("prompt-input");
    if (enterSends) {
      setText(hint, "Enter to send \u00b7 Shift+Enter for newline \u00b7 Ctrl+Enter also sends");
      if (ta) { ta.setAttribute("placeholder", "Ask the local model\u2026 (Enter to send, Shift+Enter for newline)"); }
    } else {
      setText(hint, "Ctrl+Enter to send");
      if (ta) { ta.setAttribute("placeholder", "Ask the local model\u2026 (Ctrl+Enter to send)"); }
    }
  }

  /* ----------------------- request building & streaming ------------------------------ */
  function buildWireMessages(historyList, systemPrompt) {
    var out = [];
    var sp = String(systemPrompt || "").trim();
    if (sp) {
      out.push({ role: "system", content: sp });
    }
    var slice = historyList;
    if (historyList.length > MAX_HISTORY) {
      /* Preserve the first user message so bline-router sticky_key stays pinned to the same KV cache copy. */
      slice = [historyList[0]].concat(historyList.slice(-(MAX_HISTORY - 1)));
    }
    var i;
    for (i = 0; i < slice.length; i += 1) {
      out.push(slice[i]);
    }
    return out;
  }

  function buildChatBody(model, messages, overrideParams) {
    var chat = currentChatObj();
    var params = overrideParams || readSamplingInputs() || chat.params || {};
    var wireMsgs = messages;
    /* If caller passed plain history without a leading system msg and chat has one, prepend it cleanly. */
    var sp = String(chat.system_prompt || "").trim();
    if (sp && (!wireMsgs.length || wireMsgs[0].role !== "system")) {
      wireMsgs = buildWireMessages(wireMsgs, sp);
    }
    var body = {
      model: model,
      messages: wireMsgs,
      stream: true,
      stream_options: { include_usage: true }
    };
    var spec = effortsForModel(model);
    var sel = $("effort-select");
    var effort = (sel && sel.value && spec.levels.indexOf(sel.value) >= 0) ? sel.value : spec.def;
    if (effort === "off") {
      body.enable_thinking = false;
      if (spec.mode === "effort") { body.reasoning_effort = "off"; }
    } else if (spec.mode === "toggle") {
      body.enable_thinking = true;
    } else {
      body.enable_thinking = true;
      body.reasoning_effort = effort;
    }
    if (typeof params.temperature === "number" && isFinite(params.temperature)) {
      body.temperature = params.temperature;
    }
    if (typeof params.top_p === "number" && isFinite(params.top_p)) {
      body.top_p = params.top_p;
    }
    if (typeof params.max_tokens === "number" && isFinite(params.max_tokens)) {
      body.max_tokens = Math.floor(params.max_tokens);
    }
    return body;
  }

  function setBusy(busy) {
    state.streaming = busy;
    var send = $("send-btn"), stop = $("stop-btn");
    if (send) { send.disabled = busy; }
    if (stop) { stop.disabled = !busy; }
  }

  function stopStream(silent) {
    if (state.inflight) {
      try { state.inflight.abort(); } catch (err) { /* settled */ }
    }
    if (!silent) { setMsg($("chat-msg"), "Stopping the stream ...", null); }
  }

  function persistChatTurn(chatDoc, isNew) {
    var p = isNew ? storeCreateChat(chatDoc) : storePutChat(chatDoc);
    return p.then(function (saved) {
      chatState.activeChat = saved;
      updateHeaderTitle();
      return refreshSidebar().then(function () { return saved; });
    }).catch(function (err) {
      if (err && err.status === 409 && err.current) {
        chatState.activeChat = err.current;
        setMsg($("chat-msg"), err.message, "warn");
        return refreshSidebar().then(function () { return err.current; });
      }
      return null;
    });
  }

  function streamCompletion(activeDoc, isNew, wireHistory) {
    var turn = beginAssistantTurn();
    var ctrl = new AbortController();
    state.inflight = ctrl;
    setBusy(true);

    var reqHeaders = bearer();
    reqHeaders["Content-Type"] = "application/json";
    var bodyObj = buildChatBody(state.model, buildWireMessages(wireHistory, activeDoc.system_prompt));

    return fetch(END_CHAT, {
      method: "POST",
      headers: reqHeaders,
      body: JSON.stringify(bodyObj),
      signal: ctrl.signal,
      cache: "no-store"
    }).then(function (resp) {
      if (!resp.ok) {
        return resp.text().then(function (t) {
          var m = httpErrorText(resp.status, t);
          finishAssistantTurn(turn, false, m);
          if (resp.status === 401) {
            setMsg($("chat-msg"), "The key was rejected mid-session (401). Lock and re-enter it.", "bad");
          } else {
            setMsg($("chat-msg"), m, "bad");
          }
          return null;
        });
      }
      if (!resp.body || !resp.body.getReader) {
        finishAssistantTurn(turn, false, "This browser gave no readable stream body.");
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
          var i, rec;
          for (i = 0; i < drained.events.length; i += 1) {
            rec = applySSEPayload(sseDataOf(drained.events[i]));
            if (rec.error) { continue; }
            if (rec.usage) { turn.usage = rec.usage; }
            if (rec.finish) { turn.finish = rec.finish; }
            appendReasoning(turn, rec.reasoning);
            appendContent(turn, rec.content);
          }
          return false;
        });
      }

      function loop() {
        return pump().then(function (finished) {
          if (finished) { return; }
          return loop();
        });
      }

      return loop().then(function () {
        try { decoder.decode(new Uint8Array(0), { stream: false }); } catch (err) { /* flush */ }
        if (buf !== "") {
          var rec = applySSEPayload(sseDataOf(buf));
          appendReasoning(turn, rec.reasoning);
          appendContent(turn, rec.content);
          if (rec.usage) { turn.usage = rec.usage; }
          buf = "";
        }
        finishAssistantTurn(turn, false, "");
        if (turn.usage) { chatState.lastUsage = turn.usage; }
        state.history.push({ role: "assistant", content: turn.content });
        activeDoc.messages.push({
          id: "m-" + String(activeDoc.messages.length + 1),
          role: "assistant",
          content: turn.content,
          reasoning: turn.reasoning || undefined,
          think_secs: turn.reasoning ? Math.round(turn.thinkSecs * 1000) / 1000 : undefined,
          stats: turn.stats.textContent,
          usage: turn.usage || undefined,
          created_at: Date.now() / 1000
        });
        updateContextMeter();
        return persistChatTurn(activeDoc, isNew);
      });
    }).catch(function (err) {
      if (err && err.name === "AbortError") {
        finishAssistantTurn(turn, true, "");
        if (turn.content || turn.reasoning) {
          state.history.push({ role: "assistant", content: turn.content });
          activeDoc.messages.push({
            id: "m-" + String(activeDoc.messages.length + 1),
            role: "assistant",
            content: turn.content,
            reasoning: turn.reasoning || undefined,
            think_secs: turn.reasoning ? Math.round(turn.thinkSecs * 1000) / 1000 : undefined,
            stats: turn.stats.textContent,
            usage: turn.usage || undefined,
            created_at: Date.now() / 1000
          });
          updateContextMeter();
          return persistChatTurn(activeDoc, isNew);
        }
      } else {
        finishAssistantTurn(turn, false, "Stream failed: " + (err && err.message ? err.message : String(err)));
      }
      return null;
    }).then(function () {
      state.inflight = null;
      setBusy(false);
    });
  }

  function sendChat() {
    if (state.streaming) { return; }
    var input = $("prompt-input");
    var text = input ? input.value.trim() : "";
    var img = state.pendingImage;
    if (!text && !img) { setMsg($("chat-msg"), "Type something first.", "warn"); return; }
    if (!state.model) { setMsg($("chat-msg"), "No model selected - the endpoint returned no models.", "warn"); return; }

    setMsg($("chat-msg"), "", null);
    var isNew = !(chatState.activeChat && chatState.activeChat.id);
    var doc = isNew ? Object.assign({}, chatState.draft) : chatState.activeChat;
    if (isNew) {
      clearNode($("chat-log"));
      doc.title = String(text || (img ? img.name : "Image")).replace(/\s+/g, " ").trim().slice(0, 64) || "New chat";
      doc.messages = [];
    }
    doc.model = state.model;
    doc.system_prompt = $("system-prompt-input") ? $("system-prompt-input").value.slice(0, MAX_SYSTEM_PROMPT_LEN) : (doc.system_prompt || "");
    doc.params = readSamplingInputs();

    renderUserMsg(text, img ? img.dataUrl : null, !!img);
    var wireContent = text;
    if (img) {
      wireContent = [];
      if (text) { wireContent.push({ type: "text", text: text }); }
      wireContent.push({ type: "image_url", image_url: { url: img.dataUrl } });
    }
    state.history.push({ role: "user", content: wireContent });
    doc.messages.push({
      id: "m-" + String(doc.messages.length + 1),
      role: "user",
      content: text,
      had_image: !!img || undefined,
      created_at: Date.now() / 1000
    });
    updateHeaderTitle();
    updateContextMeter();
    if (input) { input.value = ""; }
    if (img) { clearPendingImage(); }

    streamCompletion(doc, isNew, state.history);
  }

  function regenerateLast() {
    if (state.streaming) { return; }
    var doc = chatState.activeChat;
    if (!doc || !Array.isArray(doc.messages) || doc.messages.length < 1) { return; }
    if (doc.messages[doc.messages.length - 1].role === "assistant") {
      doc.messages.pop();
    }
    if (!doc.messages.length || doc.messages[doc.messages.length - 1].role !== "user") {
      return;
    }
    setMsg($("chat-msg"), "", null);
    renderActiveChatLog();
    streamCompletion(doc, false, state.history);
  }

  /* --------------------------------- unlock / lock hooks ----------------------------- */
  function onUnlock() {
    chatState.searchQuery = "";
    chatState.renamingId = null;
    chatState.confirmDeleteId = null;
    chatState.confirmClearAll = false;
    chatState.activeChat = null;
    chatState.draft = makeEmptyChat(state.model);
    if ($("chat-search-input")) { $("chat-search-input").value = ""; }
    setHidden($("chat-search-clear"), true);

    syncModelControls();
    updateHeaderTitle();
    syncSettingsUI();
    renderWelcome();

    apiListChats("").then(function (chats) {
      chatState.chats = Array.isArray(chats) ? chats : [];
      renderSidebar();
      return storeLoadPresets().then(function () {
        syncSettingsUI();
        if (chatState.chats.length > 0 && !chatState.activeChat && state.history.length === 0) {
          return selectSavedChat(chatState.chats[0].id);
        }
        if (!chatState.activeChat && state.history.length === 0) {
          renderWelcome();
        }
        return null;
      });
    });
  }

  function onLock() {
    stopStream(true);
    clearPendingImage();
    chatState.chats = [];
    chatState.activeChat = null;
    chatState.draft = makeEmptyChat("");
    chatState.presets = [];
    chatState.searchQuery = "";
    chatState.renamingId = null;
    chatState.confirmDeleteId = null;
    chatState.lastUsage = null;
    clearNode($("chat-log"));
    clearNode($("chat-list"));
  }

  /* --------------------------------- wiring ------------------------------------------ */
  var chatInited = false;
  function initChat() {
    if (chatInited) { return; }
    chatInited = true;

    if ($("send-btn")) { $("send-btn").addEventListener("click", sendChat); }
    if ($("stop-btn")) { $("stop-btn").addEventListener("click", function () { stopStream(false); }); }
    if ($("new-chat-btn")) { $("new-chat-btn").addEventListener("click", newChat); }
    if ($("sidebar-toggle-btn")) {
      $("sidebar-toggle-btn").addEventListener("click", function () {
        chatState.sidebarCollapsed = !chatState.sidebarCollapsed;
        syncSidebarVisibility();
      });
    }
    if ($("chat-title-text")) {
      $("chat-title-text").addEventListener("click", function () {
        if (chatState.activeChat && chatState.activeChat.id) {
          chatState.renamingId = chatState.activeChat.id;
          chatState.sidebarCollapsed = false;
          syncSidebarVisibility();
          renderSidebar();
        }
      });
    }
    if ($("chat-search-input")) {
      $("chat-search-input").addEventListener("input", function () {
        var val = $("chat-search-input").value;
        setHidden($("chat-search-clear"), !val.trim());
        if (chatState.searchTimer) { clearTimeout(chatState.searchTimer); }
        chatState.searchTimer = setTimeout(function () {
          chatState.searchTimer = null;
          searchChats(val);
        }, 150);
      });
    }
    if ($("chat-search-clear")) {
      $("chat-search-clear").addEventListener("click", function () {
        if ($("chat-search-input")) { $("chat-search-input").value = ""; }
        searchChats("");
      });
    }
    if ($("clear-history-btn")) {
      $("clear-history-btn").addEventListener("click", function () {
        if (!chatState.confirmClearAll) {
          chatState.confirmClearAll = true;
          setText($("clear-history-btn"), "Confirm clear");
          setTimeout(function () {
            if (chatState.confirmClearAll) {
              chatState.confirmClearAll = false;
              setText($("clear-history-btn"), "Clear all");
            }
          }, 4000);
          return;
        }
        setText($("clear-history-btn"), "Clear all");
        clearChatHistory();
      });
    }
    if ($("chat-settings-btn")) {
      $("chat-settings-btn").addEventListener("click", function () {
        chatState.settingsOpen = !chatState.settingsOpen;
        syncSettingsUI();
      });
    }
    if ($("preset-select")) {
      $("preset-select").addEventListener("change", function () {
        applyPreset($("preset-select").value);
      });
    }
    if ($("save-preset-btn")) {
      $("save-preset-btn").addEventListener("click", function () {
        var row = $("preset-save-row");
        var show = row && row.hasAttribute("hidden");
        setHidden(row, !show);
        if (show && $("preset-name-input")) { $("preset-name-input").focus(); }
      });
    }
    if ($("preset-save-confirm")) {
      $("preset-save-confirm").addEventListener("click", function () {
        saveCustomPreset($("preset-name-input") ? $("preset-name-input").value : "");
      });
    }
    if ($("preset-save-cancel")) {
      $("preset-save-cancel").addEventListener("click", function () {
        setHidden($("preset-save-row"), true);
      });
    }
    if ($("preset-name-input")) {
      $("preset-name-input").addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") { ev.preventDefault(); saveCustomPreset($("preset-name-input").value); }
        else if (ev.key === "Escape") { setHidden($("preset-save-row"), true); }
      });
    }
    if ($("delete-preset-btn")) {
      $("delete-preset-btn").addEventListener("click", function () { deleteCustomPreset(); });
    }
    if ($("reset-preset-btn")) {
      $("reset-preset-btn").addEventListener("click", function () {
        applyPreset(currentChatObj().preset_id || "default");
      });
    }
    ["system-prompt-input", "param-temperature", "param-top-p", "param-max-tokens"].forEach(function (id) {
      var node = $(id);
      if (node) { node.addEventListener("change", onSettingsInputChanged); }
    });
    if ($("export-md-btn")) {
      $("export-md-btn").addEventListener("click", function () {
        var c = currentChatObj();
        if (!c.messages || !c.messages.length) {
          setMsg($("chat-msg"), "Nothing to export yet: send a message first.", "warn");
          return;
        }
        downloadBlob(exportChatMarkdown(c), "text/markdown; charset=utf-8", slugFilename(c.title, "md"));
        setMsg($("chat-msg"), "Exported Markdown (paths and keys scrubbed).", "ok");
      });
    }
    if ($("export-json-btn")) {
      $("export-json-btn").addEventListener("click", function () {
        var c = currentChatObj();
        if (!c.messages || !c.messages.length) {
          setMsg($("chat-msg"), "Nothing to export yet: send a message first.", "warn");
          return;
        }
        downloadBlob(exportChatsJson([c]), "application/json; charset=utf-8", slugFilename(c.title, "json"));
        setMsg($("chat-msg"), "Exported JSON (paths and keys scrubbed).", "ok");
      });
    }
    if ($("export-all-btn")) {
      $("export-all-btn").addEventListener("click", function () {
        var list = chatState.chats || [];
        if (!list.length) {
          setMsg($("chat-msg"), "No saved conversations to export.", "warn");
          return;
        }
        Promise.all(list.map(function (item) { return storeGetChat(item.id); })).then(function (full) {
          var valid = full.filter(function (x) { return !!x; });
          if (!valid.length) { setMsg($("chat-msg"), "No conversations could be loaded for export.", "warn"); return; }
          downloadBlob(exportChatsJson(valid), "application/json; charset=utf-8", "bline-chats-export.json");
          setMsg($("chat-msg"), "Exported " + valid.length + " conversation(s) (paths and keys scrubbed).", "ok");
        });
      });
    }
    if ($("import-chat-btn") && $("import-chat-input")) {
      $("import-chat-btn").addEventListener("click", function () { $("import-chat-input").click(); });
      $("import-chat-input").addEventListener("change", function () {
        var files = $("import-chat-input").files;
        if (!files || !files.length) { return; }
        var file = files[0];
        $("import-chat-input").value = "";
        if (file.size > MAX_IMPORT_BYTES) {
          setMsg($("chat-msg"), "Import file is larger than 4 MiB.", "warn");
          return;
        }
        var reader = new FileReader();
        reader.addEventListener("load", function () {
          if (typeof reader.result === "string") {
            importChatsFromText(reader.result);
          }
        });
        reader.addEventListener("error", function () {
          setMsg($("chat-msg"), "Could not read that import file.", "bad");
        });
        reader.readAsText(file);
      });
    }
    if ($("enter-send-chk")) {
      $("enter-send-chk").addEventListener("change", updateComposerHint);
    }
    updateComposerHint();
    if ($("attach-btn") && $("image-input")) {
      $("attach-btn").addEventListener("click", function () { $("image-input").click(); });
      $("image-input").addEventListener("change", function () {
        var files = $("image-input").files;
        if (!files || !files.length) { return; }
        var file = files[0];
        if (!file.type || file.type.indexOf("image/") !== 0) {
          setMsg($("chat-msg"), "Pick an image file (PNG, JPEG, WebP, GIF).", "warn");
          clearPendingImage();
          return;
        }
        if (file.size > MAX_IMAGE_BYTES) {
          setMsg($("chat-msg"), "Image is larger than 20 MiB.", "warn");
          clearPendingImage();
          return;
        }
        var reader = new FileReader();
        reader.addEventListener("load", function () {
          if (typeof reader.result === "string" && reader.result.indexOf("data:image/") === 0) {
            setPendingImage(file.name || "image", reader.result);
            setMsg($("chat-msg"), "", null);
          }
        });
        reader.addEventListener("error", function () {
          setMsg($("chat-msg"), "Could not read that image file.", "bad");
          clearPendingImage();
        });
        reader.readAsDataURL(file);
      });
    }
    if ($("prompt-input")) {
      $("prompt-input").addEventListener("keydown", function (ev) {
        if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) { ev.preventDefault(); sendChat(); return; }
        if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing && $("enter-send-chk") && $("enter-send-chk").checked) {
          ev.preventDefault();
          sendChat();
        }
      });
    }

    Core.registerHook("onUnlock", onUnlock);
    Core.registerHook("onLock", onLock);
    Core.registerHook("onModelsUpdated", syncModelControls);
    Core.registerHook("onModelChanged", function () {
      syncModelControls();
      if (chatState.activeChat) { chatState.activeChat.model = state.model; }
    });
    syncSidebarVisibility();
    syncSettingsUI();
  }

  Core.registerApi({
    sseDrain: sseDrain,
    sseDataOf: sseDataOf,
    applySSEPayload: applySSEPayload,
    buildChatBody: buildChatBody,
    buildWireMessages: buildWireMessages,
    renderMarkdown: renderMarkdown,
    isSafeHref: isSafeHref,
    newChat: newChat,
    clearChatHistory: clearChatHistory,
    selectSavedChat: selectSavedChat,
    renameChat: renameChat,
    deleteChat: deleteChat,
    searchChats: searchChats,
    applyPreset: applyPreset,
    saveCustomPreset: saveCustomPreset,
    deleteCustomPreset: deleteCustomPreset,
    exportChatMarkdown: exportChatMarkdown,
    exportChatsJson: exportChatsJson,
    sanitizeExportText: sanitizeExportText,
    parseImportJson: parseImportJson,
    importChatsFromText: importChatsFromText,
    computeContextMeter: computeContextMeter,
    regenerateLast: regenerateLast,
    stopStream: stopStream,
    sendChat: sendChat,
    chatState: chatState
  });

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initChat);
  } else {
    initChat();
  }
}());
