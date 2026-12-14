/* SPDX-License-Identifier: Apache-2.0
 * Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
 *
 * B-Line theme bootstrap (served from GET /ui/assets/theme.js).
 * Runs synchronously in <head> before first paint so there is no flash.
 * localStorage holds only theme ("bline_theme"); the API key is never stored here.
 */
(function () {
  "use strict";
  var t = null;
  try { t = localStorage.getItem("bline_theme"); } catch (err) { t = null; }
  if (t !== "light" && t !== "dark") {
    t = (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches) ? "light" : "dark";
  }
  document.documentElement.setAttribute("data-theme", t);
}());
