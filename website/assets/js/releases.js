/*
 * CuePlayback (QPB) release info for cueplayback.net.
 *
 * Every download link in the HTML already points at GitHub's
 *   https://github.com/610media/cueplayback/releases/latest/download/<file>
 * URL, which starts the file download directly (no release page). This script
 * only improves on that once the GitHub API answers:
 *   - shows the version, release date and file sizes,
 *   - swaps each link for the exact versioned asset URL,
 *   - marks a platform whose file is not in the latest release yet,
 *   - highlights the visitor's own platform.
 * If the API is slow, rate-limited or blocked, the defaults keep working.
 *
 * Markup hooks:
 *   a[data-asset="CuePlayback.exe"]          link to a release asset
 *   [data-asset-size="CuePlayback.exe"]      filled with "274 MB"
 *   [data-release-version]                   filled with "v1.0.0"
 *   [data-release-date]                      filled with "Dec 12, 2026"
 *   [data-platform="windows"|"macos"]        download button for that OS
 *   [data-platform-note="macos"]             message when that file is missing
 */
(function () {
  "use strict";

  var REPO = "610media/cueplayback";
  var API = "https://api.github.com/repos/" + REPO + "/releases/latest";
  var CACHE_KEY = "qpb-release-v1";
  var CACHE_MS = 10 * 60 * 1000; // stay well inside GitHub's 60 requests/hour per visitor
  var PLATFORM_FILES = { windows: "CuePlayback.exe", macos: "CuePlayback-macOS.dmg" };

  function each(selector, fn) {
    Array.prototype.forEach.call(document.querySelectorAll(selector), fn);
  }

  function formatSize(bytes) {
    if (!bytes || bytes < 0) return "";
    var mb = bytes / (1024 * 1024);
    return mb >= 100 ? Math.round(mb) + " MB" : mb.toFixed(1) + " MB";
  }

  function formatDate(iso) {
    var d = new Date(iso);
    if (isNaN(d.getTime())) return "";
    try {
      return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
    } catch (e) {
      return iso.slice(0, 10);
    }
  }

  // ---- visitor platform: make their download the primary button ----------
  function detectPlatform() {
    var p = "";
    if (navigator.userAgentData && navigator.userAgentData.platform) p = navigator.userAgentData.platform;
    p = (p || navigator.platform || navigator.userAgent || "").toLowerCase();
    if (p.indexOf("mac") !== -1) return "macos";
    if (p.indexOf("win") !== -1) return "windows";
    return "";
  }

  function highlightPlatform() {
    var mine = detectPlatform();
    if (!mine) return;
    each("[data-download-group]", function (group) {
      var buttons = group.querySelectorAll("[data-platform]");
      Array.prototype.forEach.call(buttons, function (b) {
        var match = b.getAttribute("data-platform") === mine;
        b.classList.toggle("btn-primary", match);
        if (match && b.parentNode.firstElementChild !== b) b.parentNode.insertBefore(b, b.parentNode.firstElementChild);
      });
    });
  }

  // ---- apply release data ------------------------------------------------
  function apply(release) {
    if (!release || !release.tag_name || !Array.isArray(release.assets)) return;
    var assets = {};
    release.assets.forEach(function (a) {
      if (a && a.name && a.browser_download_url) assets[a.name] = a;
    });

    each("[data-release-version]", function (el) { el.textContent = release.tag_name; });
    if (release.published_at) {
      var date = formatDate(release.published_at);
      each("[data-release-date]", function (el) { el.textContent = date; });
    }

    each("a[data-asset]", function (a) {
      var asset = assets[a.getAttribute("data-asset")];
      if (asset && /^https:\/\/github\.com\//.test(asset.browser_download_url)) {
        a.href = asset.browser_download_url;
      }
    });
    each("[data-asset-size]", function (el) {
      var asset = assets[el.getAttribute("data-asset-size")];
      el.textContent = asset ? formatSize(asset.size) : "";
    });

    // A platform whose file is not in this release (e.g. its build is still running):
    // say so instead of sending the visitor to a missing file.
    Object.keys(PLATFORM_FILES).forEach(function (platform) {
      if (assets[PLATFORM_FILES[platform]]) return;
      each('[data-platform="' + platform + '"]', function (b) {
        b.setAttribute("aria-disabled", "true");
        b.removeAttribute("href");
      });
      each('[data-platform-note="' + platform + '"]', function (el) {
        el.textContent = (platform === "macos" ? "The macOS" : "The Windows") +
          " download for " + release.tag_name + " is still being prepared. Please check back shortly.";
      });
    });
    // Secondary links (portable zip, checksums) that this release does not have.
    each("a[data-asset][data-optional]", function (a) {
      if (!assets[a.getAttribute("data-asset")]) a.parentNode && (a.parentNode.hidden = true);
    });
  }

  function load() {
    try {
      var cached = JSON.parse(sessionStorage.getItem(CACHE_KEY) || "null");
      if (cached && Date.now() - cached.t < CACHE_MS) {
        apply(cached.r);
        return;
      }
    } catch (e) { /* storage disabled: just fetch */ }

    if (!window.fetch) return;
    var ctrl = window.AbortController ? new AbortController() : null;
    var timer = ctrl ? setTimeout(function () { ctrl.abort(); }, 6000) : null;
    fetch(API, {
      headers: { Accept: "application/vnd.github+json" },
      credentials: "omit",
      referrerPolicy: "no-referrer",
      signal: ctrl ? ctrl.signal : undefined
    })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(function (release) {
        if (!release) return;
        var slim = {
          tag_name: release.tag_name,
          published_at: release.published_at,
          assets: (release.assets || []).map(function (a) {
            return { name: a.name, size: a.size, browser_download_url: a.browser_download_url };
          })
        };
        try { sessionStorage.setItem(CACHE_KEY, JSON.stringify({ t: Date.now(), r: slim })); } catch (e) { /* ignore */ }
        apply(slim);
      })
      .catch(function () { /* offline / blocked / rate-limited: defaults stay */ })
      .then(function () { if (timer) clearTimeout(timer); });
  }

  function start() {
    highlightPlatform();
    load();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
