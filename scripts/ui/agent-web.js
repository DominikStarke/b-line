/* SPDX-License-Identifier: Apache-2.0
 * Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
 *
 * Opt-in B-Line Task 4 frontend module (served from GET /ui/assets/agent-web.js):
 *   * Toggleable read-only SKILL.md composer chips (GET /ui/api/skills, GET /ui/api/skills/<slug>).
 *   * "Used skill: ..." pill badges rendered under assistant replies (from both active composer
 *     chips and agent SSE `load_skill` tool calls; adapted from Niko1221's Strata skills-used.mjs).
 *   * Web fetch/search and MCP Ask-card formatting helpers ready to plug into agent.js.
 *
 * Security invariants:
 *   * Zero external URLs, zero dynamic code evaluation, DOM textContent sinks only, zero inline handlers.
 *   * Zero browser web-storage access: receives Bearer headers via host.getHeaders().
 *   * Strictly read-only: the browser UI can never enable web/skills/MCP or change server configs.
 *   * All skill names, descriptions, URLs, and MCP tool names render via textContent only.
 */
(function (root) {
  "use strict";

  var END_SKILLS = "/ui/api/skills";
  var SLUG_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;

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

  function isValidSlug(slug) {
    return typeof slug === "string" && SLUG_RE.test(slug);
  }

  function classifyTool(name) {
    var n = String(name || "");
    if (n === "web_fetch") { return { kind: "web", tag: "WEB", approveLabel: "Allow web access" }; }
    if (n === "web_search") { return { kind: "web", tag: "SEARCH", approveLabel: "Allow web search" }; }
    if (n === "load_skill") { return { kind: "skills", tag: "SKILL", approveLabel: "Load skill" }; }
    if (n.indexOf("mcp__") === 0) { return { kind: "mcp", tag: "MCP", approveLabel: "Approve MCP call" }; }
    return { kind: "other", tag: "TOOL", approveLabel: "Approve" };
  }

  function formatApprovalMeta(ev) {
    var info = classifyTool(ev && ev.name);
    var summary = (ev && typeof ev.summary === "string" && ev.summary)
      ? ev.summary
      : (info.approveLabel + ": " + String((ev && ev.name) || "tool"));
    var aria = info.kind === "web"
      ? "Approve web access for this chat"
      : (info.kind === "mcp" ? "Approve MCP tool call" : "Approve tool call");
    return {
      kind: info.kind,
      tag: info.tag,
      ariaLabel: aria,
      summary: summary,
      approveButtonText: info.approveLabel
    };
  }

  function extractUsedSkill(toolCallEvent, toolResultEvent) {
    if (!toolCallEvent || toolCallEvent.name !== "load_skill") { return null; }
    if (!toolResultEvent || toolResultEvent.ok !== true) { return null; }
    var args = (toolCallEvent.arguments && typeof toolCallEvent.arguments === "object")
      ? toolCallEvent.arguments : {};
    var slug = typeof args.skill === "string" ? args.skill : "";
    if (!isValidSlug(slug)) { return null; }
    return { slug: slug, name: slug };
  }

  function renderUsedSkillsBar(doc, skills) {
    if (!Array.isArray(skills) || skills.length === 0) { return null; }
    var seen = {};
    var unique = [];
    var i, item, slug, label;
    for (i = 0; i < skills.length; i += 1) {
      item = skills[i];
      if (!item) { continue; }
      slug = typeof item === "string" ? item : String(item.slug || item.name || "");
      label = typeof item === "string" ? item : String(item.name || item.slug || "");
      if (!slug || seen[slug]) { continue; }
      seen[slug] = true;
      unique.push({ slug: slug, label: label });
    }
    if (unique.length === 0) { return null; }

    var wrap = el(doc, "div", "used-skills");
    wrap.setAttribute("aria-label", "Skills used in this reply");
    for (i = 0; i < unique.length; i += 1) {
      var pill = el(doc, "span", "badge used-skill-pill", "Used skill: " + unique[i].label);
      pill.setAttribute("data-skill", unique[i].slug);
      wrap.appendChild(pill);
    }
    return wrap;
  }

  function composeSkillSystemMessage(loadedSkills) {
    if (!Array.isArray(loadedSkills) || loadedSkills.length === 0) { return ""; }
    var blocks = [];
    var i, sk;
    for (i = 0; i < loadedSkills.length; i += 1) {
      sk = loadedSkills[i];
      if (!sk || typeof sk.content !== "string" || !sk.content.trim()) { continue; }
      blocks.push(
        "### Skill: " + String(sk.name || sk.slug || "skill") +
        "\n\n" + sk.content.trim()
      );
    }
    if (blocks.length === 0) { return ""; }
    return (
      "Active read-only B-Line skills (follow these instructions for this chat; zero code execution):\n\n" +
      blocks.join("\n\n---\n\n")
    );
  }

  function create(host) {
    var doc = (host && host.document) || root.document;
    var fetchFn = (host && host.fetch) || root.fetch.bind(root);
    var st = {
      enabled: false,
      skills: [],       /* [{slug, name, description, version, tags, bytes}] */
      selected: {},     /* slug -> true */
      cache: {}         /* slug -> {slug, name, content, ...} */
    };

    function getHeaders() {
      var h = (host && host.getHeaders) ? host.getHeaders() : {};
      var out = {}, k;
      for (k in h) { if (Object.prototype.hasOwnProperty.call(h, k)) { out[k] = h[k]; } }
      return out;
    }

    function selectedMeta() {
      var out = [];
      var i, sk;
      for (i = 0; i < st.skills.length; i += 1) {
        sk = st.skills[i];
        if (st.selected[sk.slug]) { out.push(sk); }
      }
      return out;
    }

    function renderChips() {
      var bar = doc.getElementById("skills-bar");
      var list = doc.getElementById("skills-chips");
      if (!bar || !list) { return; }
      clearNode(list);
      if (!st.enabled || st.skills.length === 0) {
        setHidden(bar, true);
        return;
      }
      var i;
      for (i = 0; i < st.skills.length; i += 1) {
        (function (sk) {
          var active = !!st.selected[sk.slug];
          var btn = el(doc, "button", "skill-chip" + (active ? " active" : ""), sk.name || sk.slug);
          btn.type = "button";
          btn.setAttribute("aria-pressed", active ? "true" : "false");
          btn.setAttribute("data-skill", sk.slug);
          if (sk.description) { btn.title = sk.description; }
          btn.addEventListener("click", function () { toggleSkill(sk.slug); });
          list.appendChild(btn);
        }(st.skills[i]));
      }
      setHidden(bar, false);
    }

    function fetchSkillContent(slug) {
      if (!isValidSlug(slug)) { return Promise.resolve(null); }
      if (st.cache[slug]) { return Promise.resolve(st.cache[slug]); }
      return fetchFn(END_SKILLS + "/" + encodeURIComponent(slug), {
        method: "GET",
        headers: getHeaders(),
        cache: "no-store"
      }).then(function (resp) {
        if (!resp.ok) { return null; }
        return resp.json().then(function (obj) {
          if (obj && typeof obj === "object" && typeof obj.content === "string") {
            st.cache[slug] = obj;
            return obj;
          }
          return null;
        });
      }).catch(function () { return null; });
    }

    function toggleSkill(slug) {
      if (!isValidSlug(slug) || !st.enabled) { return; }
      if (st.selected[slug]) {
        delete st.selected[slug];
      } else {
        st.selected[slug] = true;
        fetchSkillContent(slug);
      }
      renderChips();
    }

    function fetchSkills() {
      return fetchFn(END_SKILLS, { method: "GET", headers: getHeaders(), cache: "no-store" })
        .then(function (resp) {
          if (!resp.ok) {
            st.enabled = false;
            st.skills = [];
            st.selected = {};
            st.cache = {};
            renderChips();
            return [];
          }
          return resp.json().then(function (data) {
            st.enabled = !!(data && data.enabled === true);
            st.skills = (st.enabled && Array.isArray(data.skills)) ? data.skills : [];
            renderChips();
            return st.skills;
          });
        })
        .catch(function () {
          st.enabled = false;
          st.skills = [];
          st.selected = {};
          st.cache = {};
          renderChips();
          return [];
        });
    }

    function resolveSelectedSkills() {
      var picked = selectedMeta();
      if (picked.length === 0) {
        return Promise.resolve({ systemText: "", used: [] });
      }
      var jobs = [];
      var i;
      for (i = 0; i < picked.length; i += 1) {
        jobs.push(fetchSkillContent(picked[i].slug));
      }
      return Promise.all(jobs).then(function (loaded) {
        var valid = [];
        var j;
        for (j = 0; j < loaded.length; j += 1) {
          if (loaded[j]) { valid.push(loaded[j]); }
        }
        return {
          systemText: composeSkillSystemMessage(valid),
          used: valid.map(function (s) { return { slug: s.slug, name: s.name || s.slug }; })
        };
      });
    }

    function attachUsedSkills(turnRoot, skills) {
      if (!turnRoot) { return null; }
      var existing = turnRoot.querySelector ? turnRoot.querySelector(".used-skills") : null;
      if (existing && existing.parentNode) { existing.parentNode.removeChild(existing); }
      var bar = renderUsedSkillsBar(doc, skills);
      if (bar) { turnRoot.appendChild(bar); }
      return bar;
    }

    function reset() {
      st.enabled = false;
      st.skills = [];
      st.selected = {};
      st.cache = {};
      renderChips();
    }

    return {
      state: st,
      fetchSkills: fetchSkills,
      toggleSkill: toggleSkill,
      resolveSelectedSkills: resolveSelectedSkills,
      attachUsedSkills: attachUsedSkills,
      renderChips: renderChips,
      reset: reset
    };
  }

  var api = {
    END_SKILLS: END_SKILLS,
    isValidSlug: isValidSlug,
    classifyTool: classifyTool,
    formatApprovalMeta: formatApprovalMeta,
    extractUsedSkill: extractUsedSkill,
    renderUsedSkillsBar: renderUsedSkillsBar,
    composeSkillSystemMessage: composeSkillSystemMessage,
    create: create
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  root.BLineAgentWeb = api;
}(typeof window !== "undefined" ? window : globalThis));
