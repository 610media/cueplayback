/* CuePlayback (QPB) — cueplayback.net shared behaviour. No dependencies. */
(function () {
  "use strict";

  var root = document.documentElement;
  root.classList.remove("no-js");
  root.classList.add("js");

  function $(sel, ctx) { return (ctx || document).querySelector(sel); }
  function $$(sel, ctx) { return Array.prototype.slice.call((ctx || document).querySelectorAll(sel)); }

  // ---- mobile navigation ---------------------------------------------------
  var toggle = $(".nav-toggle");
  var nav = $("#site-nav");
  if (toggle && nav) {
    var setOpen = function (open) {
      nav.classList.toggle("open", open);
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
    };
    toggle.addEventListener("click", function () { setOpen(!nav.classList.contains("open")); });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && nav.classList.contains("open")) { setOpen(false); toggle.focus(); }
    });
    nav.addEventListener("click", function (e) { if (e.target.closest("a")) setOpen(false); });
    window.addEventListener("resize", function () { if (window.innerWidth > 900) setOpen(false); });
  }

  // ---- footer year -----------------------------------------------------------
  $$("[data-year]").forEach(function (el) { el.textContent = String(new Date().getFullYear()); });

  // ---- manual: highlight the chapter in view ----------------------------------
  var tocLinks = $$(".toc a[href^='#']");
  if (tocLinks.length && "IntersectionObserver" in window) {
    var byId = {};
    tocLinks.forEach(function (a) { byId[a.getAttribute("href").slice(1)] = a; });
    var visible = {};
    var observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (en) { visible[en.target.id] = en.isIntersecting; });
      var current = null;
      $$(".chapter").some(function (ch) {
        if (visible[ch.id]) { current = ch.id; return true; }
        return false;
      });
      if (!current) return;
      tocLinks.forEach(function (a) { a.classList.remove("active"); a.removeAttribute("aria-current"); });
      if (byId[current]) { byId[current].classList.add("active"); byId[current].setAttribute("aria-current", "true"); }
    }, { rootMargin: "-90px 0px -55% 0px" });
    $$(".chapter").forEach(function (ch) { observer.observe(ch); });
  }

  // ---- docs: searchable / filterable FAQ ---------------------------------------
  var faqSearch = $("#faq-search");
  var faqs = $$(".faq");
  if (faqSearch && faqs.length) {
    var activeTopic = "all";
    var empty = $(".no-results");
    var count = $("#faq-count");
    faqs.forEach(function (d) {
      var body = $(".faq-body", d);
      d.setAttribute("data-text", (d.textContent || "").toLowerCase());
      if (body) body.setAttribute("data-html", body.innerHTML);
    });

    var escapeRe = function (s) { return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); };
    var highlight = function (node, re) {
      // Wrap matches in text nodes only (never inside tags or attributes).
      var walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT, null);
      var texts = [];
      while (walker.nextNode()) texts.push(walker.currentNode);
      texts.forEach(function (t) {
        if (!re.test(t.nodeValue)) return;
        re.lastIndex = 0;
        var frag = document.createDocumentFragment();
        var last = 0;
        t.nodeValue.replace(re, function (m, idx) {
          frag.appendChild(document.createTextNode(t.nodeValue.slice(last, idx)));
          var mark = document.createElement("mark");
          mark.textContent = m;
          frag.appendChild(mark);
          last = idx + m.length;
          return m;
        });
        frag.appendChild(document.createTextNode(t.nodeValue.slice(last)));
        t.parentNode.replaceChild(frag, t);
      });
    };

    var run = function () {
      var q = faqSearch.value.trim().toLowerCase();
      var words = q.split(/\s+/).filter(Boolean);
      var shown = 0;
      faqs.forEach(function (d) {
        var topicOk = activeTopic === "all" || (d.getAttribute("data-topic") || "").split(" ").indexOf(activeTopic) !== -1;
        var text = d.getAttribute("data-text");
        var textOk = words.every(function (w) { return text.indexOf(w) !== -1; });
        var show = topicOk && textOk;
        d.hidden = !show;
        var body = $(".faq-body", d);
        if (body) {
          body.innerHTML = body.getAttribute("data-html");
          if (show && words.length) highlight(body, new RegExp(words.map(escapeRe).join("|"), "gi"));
        }
        if (show && words.length) d.open = true;
        if (show) shown++;
      });
      if (empty) empty.classList.toggle("show", shown === 0);
      if (count) count.textContent = shown + (shown === 1 ? " question" : " questions");
    };
    faqSearch.addEventListener("input", run);
    $$(".filter").forEach(function (btn) {
      btn.addEventListener("click", function () {
        activeTopic = btn.getAttribute("data-topic");
        $$(".filter").forEach(function (b) { b.setAttribute("aria-pressed", b === btn ? "true" : "false"); });
        run();
      });
    });
    if (location.hash && location.hash.length > 1) {
      var target = document.getElementById(location.hash.slice(1));
      if (target && target.classList.contains("faq")) target.open = true;
    }
    run();
  }

  // ---- contact form ------------------------------------------------------------
  var form = $("#contact-form");
  if (form) {
    var status = $("#form-status");
    var started = $("input[name='form_started']", form);
    if (started) started.value = String(Math.floor(Date.now() / 1000));
    var email = form.getAttribute("data-email");

    var show = function (kind, html) {
      status.className = "form-status show " + kind;
      status.innerHTML = html;
      status.focus();
    };
    var mailtoHref = function () {
      var data = new FormData(form);
      var subject = "[CuePlayback] " + (data.get("topic") || "Inquiry") + (data.get("name") ? " — " + data.get("name") : "");
      var lines = [data.get("message") || "", "", "—", "Name: " + (data.get("name") || ""), "Email: " + (data.get("email") || "")];
      if (data.get("os")) lines.push("System: " + data.get("os"));
      if (data.get("version")) lines.push("CuePlayback version: " + data.get("version"));
      return "mailto:" + email + "?subject=" + encodeURIComponent(subject) + "&body=" + encodeURIComponent(lines.join("\n"));
    };
    // Cloudflare Turnstile: the widget adds a hidden cf-turnstile-response field to the
    // form. Each token is single-use, so the widget is reset after every attempt.
    var turnstileToken = function () {
      var field = $("[name='cf-turnstile-response']", form);
      if (field && field.value) return field.value;
      try { return window.turnstile ? window.turnstile.getResponse() || "" : ""; } catch (err) { return ""; }
    };
    var resetTurnstile = function () {
      try { if (window.turnstile) window.turnstile.reset(); } catch (err) { /* widget not rendered */ }
    };
    var fallback = function (reason) {
      show("err", reason + ' You can <a href="' + mailtoHref().replace(/"/g, "&quot;") +
        '">send it from your email app</a> instead (your message is filled in), or write to <a href="mailto:' +
        email + '">' + email + "</a>.");
    };

    // Result of a no-JavaScript submission (the handler redirects back with ?sent=1 / ?error=...).
    var params = new URLSearchParams(location.search);
    if (params.get("sent") === "1") show("ok", "Thanks — your message is on its way. We usually reply within one business day.");
    else if (params.get("error")) fallback("Your message couldn't be sent.");

    form.addEventListener("submit", function (e) {
      if (!window.fetch || !window.FormData) return; // plain POST to contact-handler.php
      e.preventDefault();
      if (!form.reportValidity()) return;
      var token = turnstileToken();
      if (!token) {
        show("err", window.turnstile
          ? "Please complete the verification check above the Send button, then try again."
          : "The spam check couldn't load. Please allow challenges.cloudflare.com, reload the page, or email us directly.");
        return;
      }
      var data = new FormData(form);
      data.set("cf-turnstile-response", token);
      var button = $("button[type='submit']", form);
      button.disabled = true;
      button.textContent = "Sending…";
      fetch(form.action, {
        method: "POST",
        body: data,
        headers: { Accept: "application/json" },
        credentials: "same-origin"
      })
        .then(function (res) {
          return res.json().catch(function () { return { ok: false }; }).then(function (body) {
            return { status: res.status, body: body };
          });
        })
        .then(function (r) {
          if (r.body && r.body.ok) {
            form.reset();
            if (started) started.value = String(Math.floor(Date.now() / 1000));
            show("ok", "Thanks — your message is on its way. We usually reply within one business day.");
          } else if (r.body && r.body.error && r.status >= 400 && r.status < 500 && r.status !== 404) {
            show("err", String(r.body.error).replace(/</g, "&lt;"));
          } else {
            fallback("The contact form isn't available right now.");
          }
        })
        .catch(function () { fallback("The contact form isn't available right now."); })
        .then(function () {
          resetTurnstile();
          button.disabled = false;
          button.textContent = "Send message";
        });
    });

    // Copy-email button
    $$("[data-copy]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var text = btn.getAttribute("data-copy");
        var done = function () {
          var old = btn.textContent;
          btn.textContent = "Copied";
          setTimeout(function () { btn.textContent = old; }, 1600);
        };
        if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(done, function () {});
        else {
          var ta = document.createElement("textarea");
          ta.value = text; ta.setAttribute("readonly", ""); ta.style.position = "absolute"; ta.style.left = "-9999px";
          document.body.appendChild(ta); ta.select();
          try { document.execCommand("copy"); done(); } catch (err) { /* ignore */ }
          document.body.removeChild(ta);
        }
      });
    });
  }
})();
