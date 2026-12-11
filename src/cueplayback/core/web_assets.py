"""Self-contained HTML/JS for the browser views (no external files, CDNs or fonts).

Both pages connect to ``/ws`` and re-render from the JSON the server pushes; they
reconnect on their own if CuePlayback restarts. Between pushes the countdown
interpolates locally so the clock ticks smoothly at low push rates.
"""

from __future__ import annotations

from cueplayback.utils.app_icon import favicon_link

# The qpb mark, inlined as an SVG data URI (no extra route, works offline).
FAVICON_LINK = favicon_link()

_BASE_CSS = """
:root { color-scheme: dark; --bg:#0b0d10; --panel:#14181d; --text:#e8ecf1; --muted:#8a96a3;
        --accent:#22c55e; --amber:#f59e0b; --red:#ef4444; --line:#232a32; }
* { box-sizing: border-box; }
html, body { margin:0; height:100%; background:var(--bg); color:var(--text);
  font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
.mono { font-family: ui-monospace, "Cascadia Mono", Consolas, Menlo, monospace; font-variant-numeric: tabular-nums; }
header { display:flex; align-items:center; gap:12px; padding:10px 16px; border-bottom:1px solid var(--line);
  color:var(--muted); font-size:14px; }
header b { color:var(--text); }
.dot { width:10px; height:10px; border-radius:50%; background:var(--red); flex:none; }
.dot.on { background:var(--accent); }
header nav { margin-left:auto; display:flex; gap:14px; }
header a { color:var(--muted); text-decoration:none; }
header a.cur, header a:hover { color:var(--text); }
"""

COUNTDOWN_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Countdown</title>""" + FAVICON_LINK + """
<style>""" + _BASE_CSS + """
main { height: calc(100% - 45px); display:flex; flex-direction:column; justify-content:center;
  padding: 2vh 4vw; gap: 2.2vh; }
#state { font-size: clamp(14px, 2.2vw, 28px); color:var(--muted); letter-spacing:.12em; text-transform:uppercase; }
#cue { font-size: clamp(22px, 5vw, 72px); font-weight:700; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
#remaining { font-size: clamp(64px, 19vw, 340px); font-weight:800; line-height:.95; transition: color .2s; }
#remaining.amber { color: var(--amber); }
#remaining.red { color: var(--red); }
#remaining.idle { color: #39424c; }
.bar { height: clamp(10px, 2vh, 26px); background:var(--panel); border-radius:999px; overflow:hidden; border:1px solid var(--line); }
#fill { height:100%; width:0; background:var(--accent); }
#fill.amber { background:var(--amber); } #fill.red { background:var(--red); }
.row { display:flex; justify-content:space-between; gap:20px; font-size: clamp(16px, 2.6vw, 40px); color:var(--muted); }
#next { font-size: clamp(18px, 3.2vw, 48px); padding-top: 1vh; border-top:1px solid var(--line); color:var(--muted); }
#next b { color: var(--text); }
</style></head><body>
<header><span class="dot" id="dot"></span><b id="inst">CuePlayback</b><span id="show"></span>
<nav><a class="cur" href="/countdown">Countdown</a><a href="/playlist">Playlist</a></nav></header>
<main>
  <div id="state">Connecting…</div>
  <div id="cue">—</div>
  <div id="remaining" class="mono idle">--:--</div>
  <div class="bar"><div id="fill"></div></div>
  <div class="row mono"><span id="elapsed">00:00</span><span id="duration"></span></div>
  <div id="next">NEXT: <b>—</b></div>
</main>
<script>
const $ = (id) => document.getElementById(id);
let st = null, recvAt = 0;
function fmt(s) {
  if (s == null || !isFinite(s)) return "--:--";
  s = Math.max(0, s);
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), sec = Math.floor(s % 60);
  const p = (n) => String(n).padStart(2, "0");
  return h ? `${h}:${p(m)}:${p(sec)}` : `${p(m)}:${p(sec)}`;
}
function render() {
  if (!st) return;
  const live = st.active && !st.paused && !st.loading;
  const dt = live ? (performance.now() - recvAt) / 1000 * (st.speed || 1) : 0;
  let rem = st.remaining, el = st.elapsed;
  if (rem != null) rem = Math.max(0, rem - dt);
  if (el != null) el = el + dt;
  const r = $("remaining"), f = $("fill");
  let cls = "";
  if (!st.active) cls = "idle";
  else if (rem != null && !st.looping) cls = rem < 10 ? "red" : (rem < 30 ? "amber" : "");
  r.className = "mono " + cls; f.className = cls === "idle" ? "" : cls;
  r.textContent = st.active ? (rem == null ? "∞" : "-" + fmt(Math.ceil(rem - 1e-6))) : "--:--";
  $("elapsed").textContent = st.active ? fmt(el) : "00:00";
  $("duration").textContent = st.active && st.duration ? fmt(st.duration) : "";
  const prog = st.active && st.duration ? Math.min(1, (el || 0) / st.duration) : 0;
  f.style.width = (prog * 100).toFixed(2) + "%";
}
function apply(msg) {
  st = msg; recvAt = performance.now();
  $("inst").textContent = msg.instance.name;
  $("show").textContent = msg.show ? "· " + msg.show : "";
  document.title = (msg.active ? fmt(msg.remaining) + " · " : "") + msg.instance.name;
  $("state").textContent = msg.state_label;
  $("cue").textContent = msg.cue ? (msg.cue.number ? msg.cue.number + ". " : "") + msg.cue.name : "—";
  const n = msg.next;
  $("next").innerHTML = "NEXT: <b></b>" + (n && n.duration ? " <span class='mono'></span>" : "");
  $("next").querySelector("b").textContent = n ? (n.number ? n.number + ". " : "") + n.name : "— (end of list)";
  if (n && n.duration) $("next").querySelector("span").textContent = "(" + fmt(n.duration) + ")";
  render();
}
function connect() {
  const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
  ws.onopen = () => $("dot").classList.add("on");
  ws.onmessage = (e) => { const m = JSON.parse(e.data); if (m.type === "state") apply(m); };
  ws.onclose = () => { $("dot").classList.remove("on"); $("state").textContent = "Disconnected — retrying…"; setTimeout(connect, 1500); };
}
(function loop() { render(); requestAnimationFrame(loop); })();
connect();
</script></body></html>
"""

PLAYLIST_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Playlist</title>""" + FAVICON_LINK + """
<style>""" + _BASE_CSS + """
#now { padding: 10px 16px; font-size: clamp(16px, 2.4vw, 28px); border-bottom:1px solid var(--line);
  display:flex; justify-content:space-between; gap:16px; }
#now .rem { font-weight:700; }
#now .rem.amber { color:var(--amber); } #now .rem.red { color:var(--red); }
table { width:100%; border-collapse:collapse; font-size: clamp(14px, 1.9vw, 22px); }
td { padding: 9px 10px; border-bottom:1px solid var(--line); vertical-align:middle; }
td.num { width: 3.5em; color:var(--muted); text-align:right; }
td.grp { width: 3.5em; }
td.name { width: auto; }
td.dur { width: 6em; text-align:right; color:var(--muted); }
td.type { width: 6em; color:var(--muted); font-size: .8em; text-transform:uppercase; }
.pill { display:inline-block; min-width:2.2em; text-align:center; border-radius:999px; padding:1px 8px;
  font-weight:700; font-size:.8em; color:#0b0b0b; }
tr.sep td { background:#10151a; color:var(--muted); font-weight:700; letter-spacing:.08em; text-transform:uppercase; }
tr.live td { background: rgba(34,197,94,.18); }
tr.live td.name { font-weight:700; }
tr.standby td { box-shadow: inset 0 2px 0 var(--amber), inset 0 -2px 0 var(--amber); }
tr.done td { opacity:.45; }
</style></head><body>
<header><span class="dot" id="dot"></span><b id="inst">CuePlayback</b><span id="show"></span>
<nav><a href="/countdown">Countdown</a><a class="cur" href="/playlist">Playlist</a></nav></header>
<div id="now"><span id="nowname">—</span><span class="rem mono" id="nowrem"></span></div>
<table><tbody id="rows"></tbody></table>
<script>
const $ = (id) => document.getElementById(id);
let cues = [], st = null, lastLive = null;
function fmt(s) {
  if (s == null || !isFinite(s)) return "";
  s = Math.max(0, s);
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), sec = Math.floor(s % 60);
  const p = (n) => String(n).padStart(2, "0");
  return h ? `${h}:${p(m)}:${p(sec)}` : `${p(m)}:${p(sec)}`;
}
function renderRows() {
  const live = new Set(st ? st.on_air : []), standby = st ? st.standby_id : null;
  const body = $("rows"); body.textContent = "";
  for (const c of cues) {
    const tr = document.createElement("tr");
    tr.id = "c-" + c.id;
    if (c.separator) {
      tr.className = "sep"; const td = document.createElement("td"); td.colSpan = 5; td.textContent = c.name;
      tr.appendChild(td); body.appendChild(tr); continue;
    }
    if (live.has(c.id)) tr.className = "live"; else if (c.id === standby) tr.className = "standby";
    else if (c.state === "finished") tr.className = "done";
    const cells = [["num", c.number], ["grp", ""], ["name", c.name], ["type", c.type], ["dur mono", fmt(c.duration) || "—"]];
    for (const [cls, text] of cells) { const td = document.createElement("td"); td.className = cls; td.textContent = text; tr.appendChild(td); }
    const pill = document.createElement("span"); pill.className = "pill"; pill.style.background = c.group_color;
    pill.textContent = c.group; tr.children[1].appendChild(pill);
    body.appendChild(tr);
  }
  const cur = st && st.cue ? st.cue.id : null;
  if (cur && cur !== lastLive) {
    lastLive = cur; const row = document.getElementById("c-" + cur);
    if (row) row.scrollIntoView({ block: "center", behavior: "smooth" });
  }
}
function renderNow() {
  if (!st) return;
  $("inst").textContent = st.instance.name; $("show").textContent = st.show ? "· " + st.show : "";
  $("nowname").textContent = st.cue ? "▶ " + (st.cue.number ? st.cue.number + ". " : "") + st.cue.name + "  ·  " + st.state_label : "IDLE";
  const r = $("nowrem");
  r.textContent = st.active ? (st.remaining == null ? "∞" : "-" + fmt(st.remaining)) : "";
  r.className = "rem mono " + (st.active && st.remaining != null && !st.looping ? (st.remaining < 10 ? "red" : st.remaining < 30 ? "amber" : "") : "");
}
function connect() {
  const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
  ws.onopen = () => $("dot").classList.add("on");
  ws.onmessage = (e) => {
    const m = JSON.parse(e.data);
    if (m.type === "cues") { cues = m.cues; renderRows(); }
    else if (m.type === "state") {
      const changed = !st || st.standby_id !== m.standby_id || String(st.on_air) !== String(m.on_air);
      st = m; renderNow(); if (changed) renderRows();
    }
  };
  ws.onclose = () => { $("dot").classList.remove("on"); setTimeout(connect, 1500); };
}
connect();
</script></body></html>
"""

INDEX_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>CuePlayback</title>""" + FAVICON_LINK + """<style>""" + _BASE_CSS + """
main { padding: 24px; max-width: 760px; } a { color: var(--accent); } code { color: var(--text); }
li { margin: 6px 0; color: var(--muted); }
</style></head><body>
<header><b>__NAME__</b><span>· instance id <code>__ID__</code></span></header>
<main>
<h2>Views</h2>
<ul><li><a href="/countdown">/countdown</a> — stage confidence timer</li>
<li><a href="/playlist">/playlist</a> — live cue sheet</li></ul>
<h2>REST API</h2>
<ul>
<li><code>GET /api/status</code>, <code>GET /api/cues</code></li>
<li><code>POST /api/go</code>, <code>/api/stop</code>, <code>/api/pause</code>, <code>/api/panic</code></li>
<li><code>POST /api/cue/{number}/go</code>, <code>POST /api/group/{id}/stop</code></li>
<li>Instance-scoped form: <code>/api/__ID__/go</code> (etc.)</li>
</ul>
</main></body></html>
"""
