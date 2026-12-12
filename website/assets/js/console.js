/*
 * Interactive CuePlayback (QPB) console demo for the cueplayback.net homepage.
 * Mirrors the desktop app's transport model in miniature: GO fires the standby
 * cue and advances standby; each playback group replaces only its own layer;
 * Loop / Auto-Continue / Stop decide what happens at the end of a cue; STOP and
 * PANIC fade out (press twice to cut). Keys work only while the demo has focus.
 */
(function () {
  "use strict";

  var el = document.getElementById("console-demo");
  if (!el) return;

  var GROUPS = { 1: { name: "Main", color: "#22c55e" }, 2: { name: "Graphics", color: "#3b82f6" }, 3: { name: "Audio", color: "#f59e0b" } };
  var SHOW = [
    { type: "Separator", name: "PRE-SHOW" },
    { name: "Walk-in Loop", type: "Video", group: 1, dur: 64, fps: 25, follow: "Loop", tin: "X-fade", tout: "Fade", inPt: 0, res: "1920×1080", title: "Welcome", sub: "Doors open", a: "#14532d", b: "#1e3a8a" },
    { name: "House Music Bed", type: "Audio", group: 3, dur: 150, fps: 25, follow: "Loop", tin: "Fade", tout: "Fade", inPt: 0, vol: 70 },
    { type: "Separator", name: "ACT 1" },
    { name: "Opening Titles", type: "Video", group: 1, dur: 42.5, fps: 30, follow: "Auto-Continue", tin: "Fade", tout: "X-fade", inPt: 1.2, res: "3840×2160", title: "The 2026 Summit", sub: "Opening titles", a: "#7c2d12", b: "#312e81" },
    { name: "Keynote Walk-up Sting", type: "Audio", group: 3, dur: 7.2, fps: 25, follow: "Stop", tin: "Cut", tout: "Fade", inPt: 0, vol: 100 },
    { name: "Speaker Lower Third", type: "Still", group: 2, dur: 8, fps: 25, follow: "Stop", tin: "Fade", tout: "Fade", inPt: 0, res: "1920×1080", overlay: "Dr. Ada Reyes · Chief Scientist" },
    { name: "Keynote Hold", type: "Still", group: 1, dur: 0, fps: 25, follow: "Stop", tin: "X-fade", tout: "Fade", inPt: 0, res: "1920×1080", title: "Keynote", sub: "Main stage", a: "#0f766e", b: "#1e293b" },
    { type: "Separator", name: "AWARDS" },
    { name: "Awards Package", type: "Video", group: 1, dur: 96, fps: 25, follow: "Stop", tin: "Dip White", tout: "Fade", inPt: 0, res: "1920×1080", title: "Awards 2026", sub: "Package · 1:36", a: "#a16207", b: "#581c87" },
    { name: "Blackout", type: "Blackout", group: 1, dur: 0, fps: 25, follow: "Stop", tin: "Fade", tout: "Cut", inPt: 0 }
  ];

  // number playable cues like the app (separators are skipped)
  var playable = [];
  SHOW.forEach(function (c, i) { if (c.type !== "Separator") { c.num = playable.length + 1; c.idx = i; playable.push(c); } });

  var $ = function (s) { return el.querySelector(s); };
  var list = $(".cue-list");
  var elapsedEl = $("[data-elapsed]");
  var remEl = $("[data-remaining]");
  var remBox = $(".readout.rem");
  var nowEl = $("[data-now]");
  var chip = $(".state-chip");
  var standbyEl = $("[data-standby]");
  var mainPic = $("[data-picture='main']");
  var overlay = $("[data-overlay]");
  var veil = $(".blackout-veil");
  var badge = $(".hw-badge");
  var scrub = $(".scrub");
  var played = $(".scrub .played");
  var wave = $(".scrub svg");
  var trimL = $(".scrub .trim.l");
  var trimR = $(".scrub .trim.r");
  var live = $("[data-live]");
  var stripEls = el.querySelectorAll(".groups-strip span");
  var loopBtn = $("[data-act='loop']");
  var autoBtn = $("[data-act='auto']");
  var ppBtn = $("[data-act='pause']");

  var state = {
    standby: 0,          // index into playable
    selected: playable[0],
    groups: {},          // group -> { cue, t0, pausedAt }
    last: null,          // most recently fired group (drives the readouts)
    stopArmed: 0,
    panicArmed: 0
  };

  function now() { return performance.now() / 1000; }
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function tc(sec, fps) {
    if (sec == null || !isFinite(sec)) return "--:--:--:--";
    sec = Math.max(0, sec);
    var f = Math.floor((sec - Math.floor(sec)) * fps);
    var s = Math.floor(sec);
    return pad(Math.floor(s / 3600)) + ":" + pad(Math.floor(s / 60) % 60) + ":" + pad(s % 60) + ":" + pad(f);
  }
  function short(sec) {
    if (!sec) return "∞";
    var s = Math.round(sec);
    return Math.floor(s / 60) + ":" + pad(s % 60);
  }
  function announce(text) { live.textContent = text; }

  // ---- cue list --------------------------------------------------------------
  function renderList() {
    list.innerHTML = "";
    SHOW.forEach(function (c) {
      var li = document.createElement("li");
      if (c.type === "Separator") {
        li.innerHTML = '<div class="cue-sep">——— ' + c.name + " ———</div>";
        list.appendChild(li);
        return;
      }
      var b = document.createElement("button");
      b.type = "button";
      b.className = "cue";
      b.setAttribute("role", "option");
      b.dataset.num = c.num;
      var g = GROUPS[c.group];
      var follow = c.follow === "Loop" ? '<span class="chip on">LOOP</span>' :
        c.follow === "Auto-Continue" ? '<span class="chip on">AUTO →</span>' : "";
      b.innerHTML =
        '<span class="bar"></span><span class="num">' + c.num + "</span>" +
        '<span class="name"><span class="grp g' + c.group + '">G' + c.group + "</span>" + c.name + "</span>" +
        '<span class="type">' + c.type + "</span>" +
        '<span class="meta"><span>IN <b>' + tc(c.inPt, c.fps).slice(3) + "</b></span><span>TRT <b>" + short(c.dur) + "</b></span>" +
        follow + '<span class="chip">' + c.tin + "|" + c.tout + "</span>" + (c.type === "Audio" ? '<span class="chip">♪</span>' : "") + "</span>";
      b.addEventListener("click", function () { select(c); });
      b.addEventListener("dblclick", function () { setStandby(playable.indexOf(c)); });
      c.btn = b;
      li.appendChild(b);
      list.appendChild(li);
    });
  }

  function paintList() {
    playable.forEach(function (c, i) {
      var g = state.groups[c.group];
      var isLive = g && g.cue === c;
      c.btn.classList.toggle("standby", i === state.standby && !isLive);
      c.btn.classList.toggle("live", !!isLive && !g.pausedAt);
      c.btn.classList.toggle("paused", !!isLive && !!g.pausedAt);
      c.btn.setAttribute("aria-selected", state.selected === c ? "true" : "false");
    });
    var sb = playable[state.standby];
    standbyEl.textContent = sb ? "NEXT: " + sb.num + ". " + sb.name : "NEXT: End of List";
    Array.prototype.forEach.call(stripEls, function (s) {
      s.classList.toggle("on", !!state.groups[s.getAttribute("data-g")]);
    });
  }

  // ---- inspector ---------------------------------------------------------------
  var insp = {};
  Array.prototype.forEach.call(el.querySelectorAll("[data-i]"), function (d) { insp[d.getAttribute("data-i")] = d; });
  function select(c) {
    state.selected = c;
    var g = GROUPS[c.group];
    var timed = c.type === "Video" || c.type === "Audio";
    insp.name.textContent = c.name;
    insp.type.textContent = c.type;
    insp.media.textContent = c.res ? c.res + " · " + c.fps + " fps" : (c.type === "Audio" ? "48 kHz · stereo" : "—");
    insp.trimin.textContent = timed ? tc(c.inPt, c.fps) : "—";
    insp.trimout.textContent = timed ? "End of media" : "—";
    insp.hold.textContent = timed ? "—" : (c.dur ? c.dur.toFixed(2) + " s" : "∞ Hold until GO");
    insp.follow.textContent = c.follow;
    insp.tin.textContent = c.tin + (c.tin === "Cut" ? "" : " · 1.00 s");
    insp.tout.textContent = c.tout + (c.tout === "Cut" ? "" : " · 1.00 s");
    insp.volume.textContent = c.type === "Still" || c.type === "Blackout" ? "—" : (c.vol || 100) + "%";
    insp.group.textContent = "G" + c.group + " · " + g.name;
    insp.output.textContent = "Inherit from group";
    loopBtn.setAttribute("aria-pressed", c.follow === "Loop" ? "true" : "false");
    autoBtn.setAttribute("aria-pressed", c.follow === "Auto-Continue" ? "true" : "false");
    drawWave(c);
    paintList();
  }

  // ---- waveform ------------------------------------------------------------------
  function drawWave(c) {
    var n = 120, seed = c.num * 9301 + 49297, bars = "";
    var rnd = function () { seed = (seed * 9301 + 49297) % 233280; return seed / 233280; };
    var level = c.type === "Video" || c.type === "Audio";
    for (var i = 0; i < n; i++) {
      var h = level ? 6 + rnd() * 22 + Math.sin(i / 7) * 6 : 4;
      bars += '<rect x="' + (i * 1000 / n + 1) + '" y="' + (42 - h) + '" width="' + (1000 / n - 3) + '" height="' + (2 * h) + '" rx="1.5"/>';
    }
    wave.innerHTML =
      '<g fill="#4b5563">' + Array.apply(null, Array(21)).map(function (_, i) {
        return '<rect x="' + (i * 50) + '" y="0" width="1" height="' + (i % 5 ? 5 : 10) + '"/>';
      }).join("") + "</g>" +
      '<g fill="' + (level ? "#3f8f5a" : "#3a414d") + '" transform="translate(0,6)">' + bars + "</g>";
    var timed = c.type === "Video" || c.type === "Audio";
    trimL.style.width = timed && c.inPt ? Math.min(30, (c.inPt / c.dur) * 100) + "%" : "0";
    trimR.style.width = "0";
  }

  // ---- transport -------------------------------------------------------------------
  function setStandby(i) {
    state.standby = Math.max(0, Math.min(playable.length, i));
    paintList();
    var sb = playable[state.standby];
    announce(sb ? "Standby: cue " + sb.num + ", " + sb.name : "End of list");
  }

  function fire(c) {
    if (!c) return;
    veil.classList.remove("on");
    state.panicArmed = state.stopArmed = 0;
    if (c.type === "Blackout") {
      Object.keys(state.groups).forEach(function (k) { delete state.groups[k]; });
      mainPic.classList.remove("show");
      overlay.classList.remove("show");
      state.last = null;
      setChip("IDLE");
      nowEl.textContent = "Blackout";
      announce("Cue " + c.num + " Blackout: fading to black");
      paintList();
      return;
    }
    state.groups[c.group] = { cue: c, t0: now(), pausedAt: 0 };
    state.last = c.group;
    if (c.group === 1) {
      mainPic.style.setProperty("--pic-a", c.a);
      mainPic.style.setProperty("--pic-b", c.b);
      mainPic.querySelector(".title").firstChild.nodeValue = c.title;
      mainPic.querySelector(".sub").textContent = c.sub;
      mainPic.classList.remove("show");
      void mainPic.offsetWidth; // restart the fade-in
      mainPic.classList.add("show");
    } else if (c.group === 2) {
      overlay.querySelector("span").textContent = c.overlay;
      overlay.classList.add("show");
    }
    select(c);
    announce("GO: cue " + c.num + ", " + c.name + " playing");
    tick();
  }

  function go() {
    var c = playable[state.standby];
    if (!c) { announce("End of list"); return; }
    state.standby = Math.min(playable.length, state.standby + 1);
    fire(c);
  }

  function endGroup(gid) {
    var g = state.groups[gid];
    if (!g) return;
    delete state.groups[gid];
    if (gid === "1" || gid === 1) mainPic.classList.remove("show");
    if (gid === "2" || gid === 2) overlay.classList.remove("show");
    if (state.last == gid) state.last = Object.keys(state.groups).pop() || null;
  }

  function stopAll(cut) {
    Object.keys(state.groups).forEach(endGroup);
    if (cut) { mainPic.classList.remove("show"); }
    state.last = null;
    announce(cut ? "STOP: cut to black" : "STOP: fading out");
  }

  function stop() {
    var t = now();
    var cut = t - state.stopArmed < 1.5;
    state.stopArmed = cut ? 0 : t;
    stopAll(cut);
    paintList();
  }

  function panic() {
    var t = now();
    var cut = t - state.panicArmed < 1.5;
    state.panicArmed = cut ? 0 : t;
    Object.keys(state.groups).forEach(endGroup);
    state.last = null;
    veil.classList.add("on");
    setChip("PANIC", "panic");
    announce(cut ? "PANIC: cut to black" : "PANIC: fading every output to black");
    paintList();
  }

  function pause() {
    var keys = Object.keys(state.groups);
    if (!keys.length) {
      var c = state.selected;
      if (c) { fire(c); }
      return;
    }
    var anyPlaying = keys.some(function (k) { return !state.groups[k].pausedAt; });
    var t = now();
    keys.forEach(function (k) {
      var g = state.groups[k];
      if (anyPlaying && !g.pausedAt) g.pausedAt = t;
      else if (!anyPlaying && g.pausedAt) { g.t0 += t - g.pausedAt; g.pausedAt = 0; }
    });
    announce(anyPlaying ? "Paused" : "Resumed");
    paintList();
    tick();
  }

  function setChip(text, cls) {
    chip.textContent = text;
    chip.className = "state-chip" + (cls ? " " + cls : "");
  }

  // ---- engine tick -------------------------------------------------------------------
  var raf = 0;
  function tick() {
    if (raf) return;
    raf = requestAnimationFrame(frame);
  }
  function frame() {
    raf = 0;
    var t = now();
    Object.keys(state.groups).forEach(function (k) {
      var g = state.groups[k];
      var c = g.cue;
      if (!c.dur || g.pausedAt) return;
      var el2 = t - g.t0;
      if (el2 >= c.dur) {
        if (c.follow === "Loop") g.t0 += c.dur * Math.floor(el2 / c.dur);
        else if (c.follow === "Auto-Continue") { endGroup(k); go(); }
        else endGroup(k);
      }
    });
    paint(t);
    var running = Object.keys(state.groups).some(function (k) { return !state.groups[k].pausedAt && state.groups[k].cue.dur; });
    if (running) tick();
  }

  function paint(t) {
    var g = state.last && state.groups[state.last];
    var ppPlay = ppBtn.querySelector(".tri");
    var ppBars = ppBtn.querySelector(".bars");
    if (!g) {
      elapsedEl.textContent = tc(0, 25);
      remEl.textContent = "--:--:--:--";
      remBox.classList.remove("warn", "crit");
      played.style.width = "0";
      if (!veil.classList.contains("on")) setChip("IDLE");
      if (!state.groups[1] && !veil.classList.contains("on") && nowEl.textContent !== "Blackout") nowEl.textContent = "—";
      badge.hidden = true;
      ppPlay.setAttribute("fill", "#e5e7eb"); ppBars.setAttribute("fill", "#e5e7eb");
      paintList();
      return;
    }
    var c = g.cue;
    var elapsed = (g.pausedAt || t) - g.t0;
    var rem = c.dur ? c.dur - elapsed : null;
    elapsedEl.textContent = tc(elapsed + c.inPt, c.fps);
    remEl.textContent = c.dur ? tc(rem, c.fps) : "∞ HOLD";
    remBox.classList.toggle("warn", rem != null && rem < 30 && rem >= 10);
    remBox.classList.toggle("crit", rem != null && rem < 10);
    played.style.width = c.dur ? Math.min(100, (elapsed / c.dur) * 100) + "%" : "0";
    nowEl.textContent = c.num + ". " + c.name;
    setChip(g.pausedAt ? "PAUSED" : (c.follow === "Loop" ? "LOOPING" : "PLAYING"), g.pausedAt ? "paused" : "playing");
    badge.hidden = !c.res;
    badge.textContent = (c.res || "") + " · " + c.fps.toFixed(2) + " fps · HW · 0 dropped";
    ppPlay.setAttribute("fill", g.pausedAt ? "#6b7280" : "#22c55e");
    ppBars.setAttribute("fill", g.pausedAt ? "#f59e0b" : "#6b7280");
  }

  // ---- wiring --------------------------------------------------------------------------
  var actions = {
    go: go, pause: pause, stop: stop, panic: panic,
    prev: function () { setStandby(state.standby - 1); },
    next: function () { setStandby(state.standby + 1); },
    loop: function () {
      var c = state.selected; c.follow = c.follow === "Loop" ? "Stop" : "Loop";
      renderList(); select(c);
    },
    auto: function () {
      var c = state.selected; c.follow = c.follow === "Auto-Continue" ? "Stop" : "Auto-Continue";
      renderList(); select(c);
    }
  };
  Array.prototype.forEach.call(el.querySelectorAll("[data-act]"), function (b) {
    b.addEventListener("click", function () { actions[b.getAttribute("data-act")](); });
  });

  var jump = $(".jump");
  jump.addEventListener("keydown", function (e) {
    if (e.key !== "Enter") return;
    e.preventDefault();
    e.stopPropagation();
    var n = parseInt(jump.value, 10);
    if (n >= 1 && n <= playable.length) { setStandby(n - 1); select(playable[n - 1]); }
    jump.value = "";
  });

  scrub.addEventListener("click", function (e) {
    var g = state.last && state.groups[state.last];
    if (!g || !g.cue.dur) return;
    var r = scrub.getBoundingClientRect();
    var frac = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
    var at = (g.pausedAt || now());
    g.t0 = at - frac * g.cue.dur;
    paint(now());
    tick();
  });

  // Keys follow the app's Default profile, but only while the demo has focus,
  // so the page itself still scrolls with Space and the arrow keys.
  el.addEventListener("keydown", function (e) {
    if (e.target === jump) return;
    var k = e.key;
    var handled = true;
    if (k === "Enter") go();
    else if (k === " " || k === "Spacebar") pause();
    else if (k === "Escape" && e.shiftKey) panic();
    else if (k === "Escape") stop();
    else if (k === "PageUp") actions.prev();
    else if (k === "PageDown") actions.next();
    else handled = false;
    if (handled) e.preventDefault();
  });

  renderList();
  select(playable[0]);
  paint(now());
})();
