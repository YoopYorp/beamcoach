"use strict";
/* BeamCoach dashboard. No framework, no build step. */

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const C = {};
function loadColours() {
  for (const k of ["asphalt", "asphalt-2", "asphalt-3", "line", "chalk", "chalk-dim", "chalk-faint", "pb", "faster", "slower", "kerb"])
    C[k] = css("--" + k);
}
loadColours();

const state = {
  session: null, laps: [], config: {}, mark: null, trail: [], best: null, lapNo: null,
  focus: null, voice: false, lastLive: null, sessView: { id: null, lap: null, data: null, mode: "inputs", hl: null },
};

/* ------------------------------------------------------------ helpers -- */
const MINUS = "−";
function fmtTime(s) {
  if (s == null) return "-";
  const m = Math.floor(s / 60), r = s - m * 60;
  return `${m}:${r.toFixed(3).padStart(6, "0")}`;
}
function fmtClock(s) {
  if (s == null) return "-:--.--";
  const m = Math.floor(s / 60), r = s - m * 60;
  return `${m}:${r.toFixed(1).padStart(4, "0")}`;
}
function fmtDelta(d, places = 3) {
  if (d == null) return "";
  return (d >= 0 ? "+" : MINUS) + Math.abs(d).toFixed(places);
}
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function sessionName(id, label) {
  if (label) return label;
  const m = /^(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})/.exec(id || "");
  if (!m) return id || "";
  const d = new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5]);
  return d.toLocaleString("en-AU", { weekday: "short", day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });
}
async function api(method, url, body) {
  const r = await fetch(url, {
    method, headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || `Request failed (${r.status})`);
  return data;
}
function say(el, text, isErr = false) {
  el.textContent = text || "";
  el.classList.toggle("err", !!isErr);
}
function store(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) { /* storage blocked */ } }
function recall(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : JSON.parse(v); } catch (e) { return d; } }

/* Minimal markdown for Claude's replies: headings, lists, bold, paragraphs. */
function md(text) {
  const lines = esc(text).split(/\r?\n/);
  let html = "", list = null, para = [];
  const flushPara = () => { if (para.length) { html += `<p>${para.join(" ")}</p>`; para = []; } };
  const closeList = () => { if (list) { html += `</${list}>`; list = null; } };
  const inline = (s) => s.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>").replace(/`(.+?)`/g, "<code>$1</code>");
  for (const raw of lines) {
    const ln = raw.trim();
    let m;
    if (!ln) { flushPara(); closeList(); continue; }
    if (/^FOCUS:/i.test(ln)) continue;                       // shown separately
    if ((m = /^#{1,4}\s+(.*)/.exec(ln))) { flushPara(); closeList(); html += `<h3>${inline(m[1])}</h3>`; continue; }
    if ((m = /^(\d+)[.)]\s+(.*)/.exec(ln))) { flushPara(); if (list !== "ol") { closeList(); html += "<ol>"; list = "ol"; } html += `<li>${inline(m[2])}</li>`; continue; }
    if ((m = /^[-*•]\s+(.*)/.exec(ln))) { flushPara(); if (list !== "ul") { closeList(); html += "<ul>"; list = "ul"; } html += `<li>${inline(m[1])}</li>`; continue; }
    closeList(); para.push(inline(ln));
  }
  flushPara(); closeList();
  return html;
}
function modelName(m) {
  const k = /(haiku|sonnet|opus|fable)/i.exec(m || "");
  return k ? k[1][0].toUpperCase() + k[1].slice(1).toLowerCase() : "Claude";
}
function reviewHtml(r) {
  const when = r.created ? new Date(r.created).toLocaleString("en-AU", { hour: "numeric", minute: "2-digit", day: "numeric", month: "short" }) : "";
  const th = r.usage && r.usage.output_tokens_details ? r.usage.output_tokens_details.thinking_tokens : null;
  const tok = r.usage ? ` (${r.usage.input_tokens ?? "?"} in / ${r.usage.output_tokens ?? "?"} out tokens${th ? `, ${th} of them thinking` : ""})` : "";
  return (r.focus ? `<p class="focus">${esc(r.focus)}</p>` : "") + md(r.text) +
    `<p class="meta">${r.auto ? "Automatic, " : ""}${esc(r.model || "")} ${esc(when)}${esc(tok)}</p>`;
}

/* ----------------------------------------------------------- track map -- */
function sizeCanvas(cv) {
  const dpr = window.devicePixelRatio || 1;
  const w = cv.clientWidth, h = cv.clientHeight;
  if (cv.width !== Math.round(w * dpr) || cv.height !== Math.round(h * dpr)) {
    cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr);
  }
  const ctx = cv.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return { ctx, w, h };
}
function speedColour(kmh, lo, hi) {
  // slow = slate blue, fast = chalk; a sequential ramp in one hue family
  const t = Math.max(0, Math.min(1, (kmh - lo) / ((hi - lo) || 1)));
  const a = [86, 110, 150], b = [233, 230, 222];
  return `rgb(${a.map((v, i) => Math.round(v + (b[i] - v) * t)).join(",")})`;
}
function inputColour(thr, brk) {
  if (brk > 0.05) return C.slower;
  if (thr > 0.2) return C.faster;
  return C["chalk-dim"];
}
/* opts: {paths:[{pts,kind:'main'|'ghost'}], car:[x,y], mark:[x,y,hx,hy], labels:[{x,y,text,hl}], mode} */
function drawTrack(cv, opts) {
  const { ctx, w, h } = sizeCanvas(cv);
  ctx.clearRect(0, 0, w, h);
  const all = [];
  for (const p of opts.paths) if (p.pts) for (const q of p.pts) all.push(q);
  if (opts.car) all.push(opts.car);
  if (all.length < 2) {
    ctx.fillStyle = C["chalk-faint"]; ctx.font = `14px ${css("--font")}`; ctx.textAlign = "center";
    ctx.fillText(opts.emptyText || "The map draws itself as you drive.", w / 2, h / 2);
    return;
  }
  let minx = Infinity, maxx = -Infinity, miny = Infinity, maxy = -Infinity;
  for (const q of all) { minx = Math.min(minx, q[0]); maxx = Math.max(maxx, q[0]); miny = Math.min(miny, q[1]); maxy = Math.max(maxy, q[1]); }
  const pad = 28;
  const s = Math.min((w - pad * 2) / Math.max(maxx - minx, 1), (h - pad * 2) / Math.max(maxy - miny, 1), (Math.min(w, h) - pad * 2) / 60 * 4);
  const ox = (w - (maxx - minx) * s) / 2, oy = (h - (maxy - miny) * s) / 2;
  const X = (x) => ox + (x - minx) * s, Y = (y) => h - (oy + (y - miny) * s);   // world y is up
  let lo = Infinity, hi = -Infinity;
  for (const p of opts.paths) if (p.kind === "main" && p.pts) for (const q of p.pts) { lo = Math.min(lo, q[2]); hi = Math.max(hi, q[2]); }

  ctx.lineCap = "round"; ctx.lineJoin = "round";
  for (const p of opts.paths) {
    if (!p.pts || p.pts.length < 2) continue;
    if (p.kind === "ghost") {
      ctx.strokeStyle = C.pb; ctx.globalAlpha = 0.35; ctx.lineWidth = 7;
      ctx.beginPath(); p.pts.forEach((q, i) => (i ? ctx.lineTo(X(q[0]), Y(q[1])) : ctx.moveTo(X(q[0]), Y(q[1])))); ctx.stroke();
      ctx.globalAlpha = 1;
      continue;
    }
    ctx.lineWidth = 3;
    for (let i = 1; i < p.pts.length; i++) {
      const a = p.pts[i - 1], b = p.pts[i];
      if (Math.hypot(b[0] - a[0], b[1] - a[1]) > 60) continue;         // reset/teleport gap
      ctx.strokeStyle = opts.mode === "speed" ? speedColour(b[2], lo, hi) : inputColour(b[3], b[4]);
      ctx.beginPath(); ctx.moveTo(X(a[0]), Y(a[1])); ctx.lineTo(X(b[0]), Y(b[1])); ctx.stroke();
    }
  }
  if (opts.mark) {
    const [mx, my, hx, hy] = opts.mark, L = 14;
    ctx.strokeStyle = C.kerb; ctx.lineWidth = 3;
    ctx.beginPath(); ctx.moveTo(X(mx) - hy * L, Y(my) - hx * L); ctx.lineTo(X(mx) + hy * L, Y(my) + hx * L); ctx.stroke();
  }
  if (opts.labels) {
    ctx.font = `600 12px ${css("--font")}`; ctx.textAlign = "center"; ctx.textBaseline = "middle";
    for (const lb of opts.labels) {
      const x = X(lb.x), y = Y(lb.y);
      ctx.fillStyle = lb.hl ? C.kerb : C.asphalt;
      ctx.strokeStyle = lb.hl ? C.kerb : C["chalk-dim"]; ctx.lineWidth = 1.5;
      ctx.beginPath(); ctx.arc(x, y, 11, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
      ctx.fillStyle = lb.hl ? C.asphalt : C.chalk; ctx.fillText(lb.text, x, y + 0.5);
    }
  }
  if (opts.car) {
    ctx.fillStyle = C.kerb; ctx.strokeStyle = C.asphalt; ctx.lineWidth = 2;
    ctx.beginPath(); ctx.arc(X(opts.car[0]), Y(opts.car[1]), 6, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
  }
}

/* --------------------------------------------------------- delta chart -- */
function drawDelta(cv, curve, corners, hl) {
  const { ctx, w, h } = sizeCanvas(cv);
  ctx.clearRect(0, 0, w, h);
  if (!curve || curve.length < 2) return;
  const padL = 44, padR = 10, padT = 22, padB = 22;
  const maxD = curve[curve.length - 1][0] || 1;
  let lo = 0, hi = 0;
  for (const [, d] of curve) { lo = Math.min(lo, d); hi = Math.max(hi, d); }
  const lim = Math.max(Math.abs(lo), Math.abs(hi), 0.1);
  const X = (d) => padL + (d / maxD) * (w - padL - padR);
  const Y = (v) => padT + (1 - (v + lim) / (2 * lim)) * (h - padT - padB);
  ctx.font = `12px ${css("--font")}`;
  // corner bands
  for (const c of corners || []) {
    const x0 = X(c.span_m[0]), x1 = X(c.span_m[1]);
    ctx.fillStyle = c.T === hl ? "rgba(240,195,60,.14)" : "rgba(233,230,222,.04)";
    ctx.fillRect(x0, padT, Math.max(1, x1 - x0), h - padT - padB);
    ctx.fillStyle = c.T === hl ? C.kerb : C["chalk-faint"]; ctx.textAlign = "center";
    ctx.fillText("T" + c.T, (x0 + x1) / 2, padT - 8);
  }
  // zero line + axis labels
  ctx.strokeStyle = C.line; ctx.lineWidth = 1;
  ctx.beginPath(); ctx.moveTo(padL, Y(0)); ctx.lineTo(w - padR, Y(0)); ctx.stroke();
  ctx.fillStyle = C["chalk-faint"]; ctx.textAlign = "right"; ctx.textBaseline = "middle";
  ctx.fillText("+" + lim.toFixed(2) + "s", padL - 6, Y(lim));
  ctx.fillText("0", padL - 6, Y(0));
  ctx.fillText(MINUS + lim.toFixed(2) + "s", padL - 6, Y(-lim));
  ctx.textAlign = "left"; ctx.textBaseline = "alphabetic";
  ctx.fillText("slower than best", padL + 4, padT + 12);
  ctx.fillText("faster", padL + 4, h - padB - 4);
  // filled delta: red above zero, green below
  for (const [sign, col] of [[1, C.slower], [-1, C.faster]]) {
    ctx.beginPath(); ctx.moveTo(X(curve[0][0]), Y(0));
    for (const [d, v] of curve) ctx.lineTo(X(d), Y(sign > 0 ? Math.max(v, 0) : Math.min(v, 0)));
    ctx.lineTo(X(curve[curve.length - 1][0]), Y(0)); ctx.closePath();
    ctx.fillStyle = col; ctx.globalAlpha = 0.28; ctx.fill(); ctx.globalAlpha = 1;
  }
  ctx.strokeStyle = C.chalk; ctx.lineWidth = 1.5;
  ctx.beginPath(); curve.forEach(([d, v], i) => (i ? ctx.lineTo(X(d), Y(v)) : ctx.moveTo(X(d), Y(v)))); ctx.stroke();
  ctx.fillStyle = C["chalk-faint"]; ctx.textAlign = "right";
  ctx.fillText(`${Math.round(maxD)} m`, w - padR, h - 6);
}

/* -------------------------------------------------------------- voice -- */
function speak(text) {
  if (!state.voice || !("speechSynthesis" in window) || !text) return;
  const u = new SpeechSynthesisUtterance(text);
  u.lang = "en-AU"; u.rate = 1.05;
  const v = speechSynthesis.getVoices().find((x) => x.lang === "en-AU") || speechSynthesis.getVoices().find((x) => x.lang.startsWith("en"));
  if (v) u.voice = v;
  speechSynthesis.speak(u);
}
function spokenTime(s) {
  const m = Math.floor(s / 60), r = (s - m * 60).toFixed(1);
  return m ? `${m} ${r}` : r;
}
function setVoice(on) {
  state.voice = on; store("voice", on);
  const b = $("#btn-voice");
  b.setAttribute("aria-pressed", String(on)); b.textContent = on ? "Voice on" : "Voice off";
}

/* --------------------------------------------------------------- live -- */
function renderLaps() {
  const tb = $("#live-laps tbody");
  tb.innerHTML = state.laps.slice().reverse().map((l) => {
    const d = l.best ? "Best" : (l.delta != null ? fmtDelta(l.delta) : "");
    return `<tr class="${l.best ? "is-best" : ""} ${l.valid ? "" : "invalid"}">
      <td>${l.n}</td><td>${fmtTime(l.time)}</td>
      <td class="${!l.best && l.delta > 0 ? "pos" : ""}">${esc(d)}${l.valid ? "" : " (invalid)"}</td>
      <td><button class="link" data-review="${l.n}">Review</button><a class="link" href="#sessions/${esc(state.session)}/${l.n}">Analyse</a></td></tr>`;
  }).join("");
  $("#laps-empty").hidden = state.laps.length > 0 || !!state.mark;
  $("#live-laps").hidden = state.laps.length === 0;
  if (state.mark && !state.laps.length) { $("#laps-empty").hidden = false; $("#laps-empty").textContent = "Timing your first lap."; }
}

let mapQueued = false;
function queueLiveMap() {
  if (mapQueued || document.hidden || state.tab !== "live") return;
  mapQueued = true;
  requestAnimationFrame(() => {
    mapQueued = false;
    const L = state.lastLive;
    drawTrack($("#live-map"), {
      paths: [{ pts: state.best, kind: "ghost" }, { pts: state.trail, kind: "main" }],
      car: L && L.x != null ? [L.x, L.y] : null, mark: state.mark, mode: "inputs",
    });
  });
}

function onLive(L) {
  state.lastLive = L;
  $("#feed-ms").classList.toggle("ok", !!L.ms);
  $("#feed-og").classList.toggle("ok", !!L.og);
  $("#feed-ext").classList.toggle("ok", !!L.ext);
  $("#feed-ext").classList.toggle("blocked", !!L.ext_blocked);
  $("#feed-ext").title = L.ext_blocked
    ? "BeamMP has switched the BeamCoach Telemetry mod off on this server. Drive in single player for detailed data."
    : "BeamCoach Telemetry mod: steering, tyre slip, suspension, exact inputs";
  if (L.spd == null) return;
  $("#spd").textContent = Math.round(L.spd);
  $("#gear").textContent = L.gear < 0 ? "R" : L.gear === 0 ? "N" : L.gear;
  $("#thr-bar").style.setProperty("--v", `${Math.round(L.thr * 100)}%`);
  $("#brk-bar").style.setProperty("--v", `${Math.round(L.brk * 100)}%`);
  $("#abs-ind").classList.toggle("on", !!L.abs);
  $("#tc-ind").classList.toggle("on", !!L.tc);
  $("#rpm").textContent = `${L.rpm.toLocaleString("en-AU")} rpm`;
  $("#lap-no").textContent = L.lap ? `Lap ${L.lap}` : "Not timing";
  $("#lap-clock").textContent = L.lap_t != null ? fmtClock(L.lap_t) : "-:--.--";
  $("#last-t").textContent = L.last_t != null ? fmtTime(L.last_t) : "-";
  $("#best-t").textContent = L.best_t != null ? fmtTime(L.best_t) : "-";
  const dEl = $("#delta"), note = $("#delta-note");
  if (L.delta != null) {
    dEl.className = "delta " + (L.delta <= 0 ? "faster" : "slower");
    $("#delta-val").textContent = fmtDelta(L.delta, 2);
    note.textContent = L.delta <= 0 ? "Up on your best lap" : "Down on your best lap";
  } else {
    dEl.className = "delta none";
    $("#delta-val").textContent = "No delta";
    note.textContent = !L.marked ? "Mark a start line to start timing" : (L.best_t ? "Past your best lap's distance" : "Live delta starts after your first full lap");
  }
  if (L.lap && L.lap !== state.lapNo) { state.lapNo = L.lap; state.trail = []; }
  if (L.x != null) {
    const t = state.trail, last = t[t.length - 1];
    if (!last || Math.hypot(L.x - last[0], L.y - last[1]) > 2) t.push([L.x, L.y, L.spd, L.thr, L.brk]);
    if (t.length > 6000) t.splice(0, t.length - 6000);
  }
  queueLiveMap();
}

function showLiveReview(r) {
  const box = $("#coach-live");
  if (r.state === "running") { box.innerHTML = `<p class="running">${esc(modelName(r.model))} is reviewing ${r.lap ? "lap " + r.lap : "your recent driving"}</p>`; return; }
  if (r.state === "error") { box.innerHTML = `<p class="msg err">${esc(r.error)}</p>`; return; }
  box.innerHTML = `<h3>${r.lap ? "Lap " + r.lap : "Recent driving"}</h3>` + reviewHtml({ ...r, focus: null });
  if (r.focus) { state.focus = r.focus; $("#focus").textContent = r.focus; $("#focus").hidden = false; }
}

async function refreshState() {
  const s = await api("GET", "/api/state");
  state.session = s.session; state.laps = s.laps; state.mark = s.mark; state.best = s.best;
  state.config = s.config; state.trail = s.current || []; state.focus = s.focus;
  $("#session-name").textContent = sessionName(s.session, s.label);
  if (s.focus) { $("#focus").textContent = s.focus; $("#focus").hidden = false; } else $("#focus").hidden = true;
  $("#btn-mark").textContent = s.mark ? "Move start line here" : "Mark start line";
  $("#tune-line").innerHTML = s.tune
    ? `Tune: <a href="#tune">${esc(s.tune.name)}</a> on the ${esc(s.tune.model)}${s.tune.version > 1 ? `, version ${s.tune.version}` : ""}`
    : `<a href="#tune">Attach your tune</a> so reviews know your setup.`;
  renderLaps(); queueLiveMap();
}

async function requestReview(sid, lap, msgEl, kind) {
  if (!state.config.has_api_key) {
    const q = new URLSearchParams({ session: sid }); if (lap) q.set("lap", lap); if (kind) q.set("kind", kind);
    const { prompt } = await api("GET", "/api/prompt?" + q);
    try { await navigator.clipboard.writeText(prompt); say(msgEl, "No API key set, so the prompt was copied instead. Paste it into a Claude chat, or add a key in Settings."); }
    catch (e) { say(msgEl, "No API key set. Add one in Settings, or use Copy prompt on the Sessions page.", true); }
    return;
  }
  const r = await api("POST", "/api/review", { session: sid, lap, kind });
  say(msgEl, r.started ? "" : "That review is already running.");
}

/* ----------------------------------------------------------- sessions -- */
async function loadSessionList() {
  const list = await api("GET", "/api/sessions");
  const ul = $("#sess-ul");
  if (!list.length) { ul.innerHTML = `<li class="empty">No sessions yet. They're recorded automatically while you drive.</li>`; return list; }
  ul.innerHTML = list.map((s) => `<li><button data-sid="${esc(s.id)}" aria-current="${s.id === state.sessView.id}">
      <span class="s-name">${esc(sessionName(s.id, s.label))}${s.live ? '<span class="rec">recording</span>' : ""}</span>
      <span class="s-meta">${s.laps} ${s.laps === 1 ? "lap" : "laps"}</span>
      <span class="s-best">${s.best != null ? fmtTime(s.best) : ""}</span></button></li>`).join("");
  return list;
}

async function openSession(sid, lapN) {
  state.sessView.id = sid;
  $$("#sess-ul button").forEach((b) => b.setAttribute("aria-current", String(b.dataset.sid === sid)));
  const det = $("#sess-detail");
  const s = await api("GET", "/api/sessions/" + sid);
  det.innerHTML = ""; det.append($("#tpl-detail").content.cloneNode(true));
  const inp = $(".label-input", det);
  inp.value = s.label || ""; inp.placeholder = sessionName(sid, "");
  $(".when", det).textContent = s.label ? sessionName(sid, "") : "";
  inp.addEventListener("change", async () => { await api("POST", "/api/sessions/" + sid, { label: inp.value }); loadSessionList(); if (s.live) refreshState(); });
  const del = $(".del", det);
  if (s.live) del.hidden = true;
  del.addEventListener("click", async () => {
    if (!confirm("Delete this session and its reviews? This can't be undone.")) return;
    await api("DELETE", "/api/sessions/" + sid); state.sessView.id = null; location.hash = "#sessions"; route();
  });
  const chips = $(".lap-chips", det);
  if (!s.laps.length) {
    chips.innerHTML = "";
    $(".lap-view", det).innerHTML = `<p class="empty">No timed laps here. Mark a start line next time to get lap comparisons. You can still review the driving as one run.</p>
      <div class="lap-review-actions"><button class="primary" data-runreview>Review whole session</button><button data-runprompt>Copy prompt</button><span class="msg" role="status"></span></div>
      <div class="review run-out">${s.run_reviews.map(reviewHtml).join('<div class="past-review"></div>')}</div>`;
    return;
  }
  chips.innerHTML = s.laps.map((l) => `<button role="tab" data-lap="${l.n}" class="${l.best ? "is-best" : ""} ${l.valid ? "" : "invalid"}" title="${l.valid ? "" : "Invalid: paused or reset during the lap"}">L${l.n} ${fmtTime(l.time)}</button>`).join("");
  const best = s.laps.find((l) => l.best);
  openLap(sid, lapN || (best ? best.n : s.laps[s.laps.length - 1].n));
}

function cornerCells(c, cmp) {
  const w = (cond, v) => `<td class="${cond ? "warnc" : ""}">${v}</td>`;
  const vb = cmp ? cmp.time_vs_best_s : null;
  return `<td>T${c.T}</td><td>${c.dir === "L" ? "Left" : "Right"}</td>
    <td>${c.brake_point_m != null ? c.brake_point_m + " m" : (c.lifted_instead_of_braking ? "lift" : "-")}</td>
    <td>${c.entry_kmh}</td><td>${c.min_kmh}</td><td>${c.exit_kmh}</td>
    ${w(false, c.trail_brake_s)}${w(c.coast_s > 0.3, c.coast_s)}${w(c.lifts_on_exit >= 2, c.lifts_on_exit)}
    ${w(c.abs_active_s > 0.5, c.abs_active_s)}${w(c.oversteer_events > 0, c.oversteer_events == null ? "-" : `${c.oversteer_entry} / ${c.oversteer_exit}`)}
    <td class="${vb > 0.05 ? "pos" : vb < -0.05 ? "neg" : ""}">${vb != null ? fmtDelta(vb) : ""}</td>`;
}

function redrawLap() {
  const v = state.sessView, D = v.data;
  if (!D) return;
  const cv = $("#lap-map");
  if (cv) drawTrack(cv, {
    paths: [{ pts: D.best_path, kind: "ghost" }, { pts: D.path, kind: "main" }],
    labels: D.corners.map((c) => ({ x: c.xy_apex[0], y: c.xy_apex[1], text: c.T, hl: c.T === v.hl })),
    mode: v.mode,
  });
  const dc = $("#delta-canvas");
  if (dc) drawDelta(dc, D.delta_curve, D.corners, v.hl);
  $$("table.corners tbody tr").forEach((tr) => tr.classList.toggle("hl", +tr.dataset.t === v.hl));
}

async function openLap(sid, n) {
  const v = state.sessView;
  v.lap = n;
  $$(".lap-chips button").forEach((b) => b.setAttribute("aria-selected", String(+b.dataset.lap === n)));
  history.replaceState(null, "", `#sessions/${sid}/${n}`);
  const view = $(".lap-view");
  view.innerHTML = `<p class="running">Analysing lap ${n}</p>`;
  let D;
  try { D = await api("GET", `/api/sessions/${sid}/laps/${n}`); }
  catch (e) { view.innerHTML = `<p class="msg err">${esc(e.message)}</p>`; return; }
  v.data = D; v.hl = null;
  const cmpBy = {}; if (D.comparison) for (const c of D.comparison.corners) cmpBy[c.T] = c;
  const st = D.stats;
  const isBest = D.best && D.best.n === n;
  const dTot = D.comparison ? D.comparison.total_delta_s : null;
  view.innerHTML = `
    <div class="lap-top">
      <div>
        <div class="lap-title"><span class="t" style="${isBest ? "color:var(--pb)" : ""}">${fmtTime(D.lap.time)}</span>
          ${isBest ? '<span class="sub">Best lap</span>' : dTot != null ? `<span class="d ${dTot > 0 ? "pos" : "neg"}">${fmtDelta(D.lap.time - D.best.time)}</span><span class="sub">to lap ${D.best.n}</span>` : ""}
          ${D.lap.valid ? "" : '<span class="sub">Invalid lap</span>'}
          ${D.tune ? `<span class="tune-chip">Tune <a href="#tune/${esc(sid)}">${esc(D.tune.name)}</a>${D.tune.versions > 1 ? `, version ${D.tune.version}` : ""}</span>` : ""}</div>
        <div class="stats">
          <div><span>Top speed</span><b>${st.top_speed_kmh} km/h</b></div>
          <div><span>Average</span><b>${st.avg_speed_kmh} km/h</b></div>
          <div><span>Full throttle</span><b>${st.full_throttle_pct}%</b></div>
          <div><span>Braking</span><b>${st.braking_pct}%</b></div>
          <div><span>Coasting</span><b>${st.coasting_pct}%</b></div>
          <div><span>Peak lateral</span><b>${st.peak_lat_g} g</b></div>
          <div><span>Peak braking</span><b>${st.peak_decel_g} g</b></div>
          <div><span>ABS / TC on</span><b>${st.abs_active_s} / ${st.tc_active_s} s</b></div>
        </div>
        ${D.comparison && D.comparison.biggest_losses.length ? `<p class="hint">Most time lost at ${D.comparison.biggest_losses.map((t) => "T" + t).join(", ")}.</p>` : ""}
      </div>
      <figure class="lap-map" style="margin:0">
        <canvas id="lap-map" aria-label="Map of lap ${n}"></canvas>
        <div class="map-mode" role="group" aria-label="Colour the line by">
          <button data-mode="inputs" aria-pressed="${v.mode === "inputs"}">Pedals</button>
          <button data-mode="speed" aria-pressed="${v.mode === "speed"}">Speed</button>
          ${D.best_path ? '<span class="key" style="margin-left:8px"><i class="k-best"></i>Best lap</span>' : ""}
        </div>
      </figure>
    </div>
    ${D.delta_curve ? `<div class="delta-chart"><canvas id="delta-canvas" aria-label="Time gained and lost against the best lap"></canvas></div>` : ""}
    <div class="corners-wrap"><table class="corners">
      <thead><tr><th>Corner</th><th>Dir</th><th title="Distance from the start line where braking began">Brakes at</th><th>Entry km/h</th><th>Min</th><th>Exit</th>
      <th title="Seconds still braking after turning in">Trail s</th><th title="Seconds with neither pedal between brake and throttle">Coast s</th>
      <th title="Throttle lifts after getting back on the power">Lifts</th><th title="Seconds ABS was working">ABS s</th><th title="Moments the car rotated faster than its path: before the apex / after it">Oversteer in / out</th><th>To best</th></tr></thead>
      <tbody>${D.corners.map((c) => `<tr data-t="${c.T}">${cornerCells(c, cmpBy[c.T])}</tr>`).join("")}</tbody>
    </table>${D.corners.length ? "" : '<p class="empty">No corners found above the lateral-g threshold. Lower it in Settings.</p>'}</div>
    <h2>Coaching</h2>
    <div class="lap-review-actions">
      <button class="primary" data-review-lap>${D.reviews.length ? "Review again" : "Get Claude's review"}</button>
      <button data-copy-prompt>Copy prompt</button>
      <span class="msg" role="status"></span>
    </div>
    <div class="review lap-review">${D.reviewing ? '<p class="running">Claude is reviewing this lap</p>' : ""}${D.reviews.map(reviewHtml).join('<div class="past-review"></div>') || (D.reviewing ? "" : '<p class="empty">No review yet for this lap.</p>')}</div>`;
  redrawLap();
}

/* --------------------------------------------------------------- tune -- */
const tuneView = { sid: null, data: null, version: null, onlyChanged: false, configs: null, model: null };

function whenSaved(ts) {
  const d = typeof ts === "number" ? new Date(ts * 1000) : new Date(ts);
  const now = new Date();
  const time = d.toLocaleTimeString("en-AU", { hour: "numeric", minute: "2-digit" });
  return d.toDateString() === now.toDateString() ? `today ${time}` : `${d.toLocaleDateString("en-AU", { day: "numeric", month: "short" })} ${time}`;
}
function fmtVal(v, unit) {
  if (v == null || v === "") return "-";
  if (typeof v !== "number") return esc(v);
  const a = Math.abs(v);
  const txt = a >= 1000 ? Math.round(v).toLocaleString("en-AU") : a >= 100 ? v.toFixed(0) : a >= 10 ? (+v.toFixed(1)).toString() : (+v.toFixed(3)).toString();
  return esc(txt) + (unit ? `<small> ${esc(unit)}</small>` : "");
}

async function loadConfigs() {
  const c = await api("GET", "/api/tune/configs");
  tuneView.configs = c;
  const sel = $("#veh-select");
  $("#folder-note").textContent = c.user_folder
    ? `Reading configs from ${c.user_folder} (${c.found}).${c.install ? "" : " Game folder not found, so settings show raw values without names or ranges. Set it in Settings."}`
    : `BeamNG user folder ${c.found}.`;
  if (!c.vehicles.length) {
    sel.innerHTML = ""; sel.disabled = true;
    $("#cfg-ul").innerHTML = `<li class="empty">${c.user_folder ? "No saved configs yet. Save one in BeamNG and it appears here." : "Set your BeamNG user folder in Settings."}</li>`;
    return;
  }
  sel.disabled = false;
  const latest = tuneView.data && tuneView.data.versions.length ? tuneView.data.versions[tuneView.data.versions.length - 1] : null;
  if (!tuneView.model || !c.vehicles.some((v) => v.model === tuneView.model))
    tuneView.model = latest && c.vehicles.some((v) => v.model === latest.model) ? latest.model : c.vehicles[0].model;
  sel.innerHTML = c.vehicles.map((v) => `<option value="${esc(v.model)}" ${v.model === tuneView.model ? "selected" : ""}>${esc(v.model)} (${v.configs.length})</option>`).join("");
  renderCfgList();
}
function renderCfgList() {
  const c = tuneView.configs; if (!c) return;
  const veh = c.vehicles.find((v) => v.model === tuneView.model);
  const d = tuneView.data, latest = d && d.versions.length ? d.versions[d.versions.length - 1] : null;
  $("#cfg-ul").innerHTML = (veh ? veh.configs : []).map((p) => {
    const on = latest && latest.model === veh.model && latest.name === p.name;
    return `<li><button class="${on ? "on" : ""}" data-attach-model="${esc(veh.model)}" data-attach-name="${esc(p.name)}"
      title="${on ? "Attached" : "Use this tune for " + (d && d.live ? "laps from now on" : "this session")}">
      <span>${esc(p.name)}</span><span class="when">${whenSaved(p.mtime)}</span></button></li>`;
  }).join("");
}

async function openTune(sid) {
  tuneView.sid = sid || state.session;
  const d = await api("GET", "/api/tune/" + tuneView.sid);
  const fresh = !tuneView.data || tuneView.data.session !== d.session || tuneView.data.versions.length !== d.versions.length;
  tuneView.data = d;
  if (fresh || tuneView.version == null || tuneView.version > d.versions.length) tuneView.version = d.versions.length;
  renderTune(); renderCfgList();
}

function setupTable(v) {
  const rows = v.vars.filter((x) => !tuneView.onlyChanged || x.changed);
  if (!rows.length) return `<p class="empty">${v.vars.length ? "Every setting is at its default." : "This config has no tuning settings saved."}</p>`;
  let html = "", cat = null;
  for (const x of rows) {
    if (x.category !== cat) { cat = x.category; html += `<tr class="cat"><td colspan="4">${esc(cat)}</td></tr>`; }
    let bar = "";
    if (typeof x.min === "number" && typeof x.max === "number" && x.max !== x.min && typeof x.display === "number") {
      const pos = (val) => Math.max(0, Math.min(100, ((val - x.min) / (x.max - x.min)) * 100));
      bar = `<div class="range" title="Range ${x.min} to ${x.max}${x.default != null ? ", default " + x.default : ""}">
        ${typeof x.default === "number" ? `<i class="def" style="left:${pos(x.default)}%"></i>` : ""}<i class="cur" style="left:${pos(x.display)}%"></i></div>`;
    }
    html += `<tr class="${x.changed ? "changed" : "same"}" title="${esc(x.description || x.name)}">
      <td>${esc((x.sub ? x.sub + " " : "") + x.title)}</td><td class="val">${fmtVal(x.display, x.unit)}</td><td>${bar}</td>
      <td class="sub">${x.default != null && x.changed ? "default " + fmtVal(x.default, "") : ""}</td></tr>`;
  }
  return `<table class="setup"><tbody>${html}</tbody></table>`;
}

function renderTune() {
  const d = tuneView.data, main = $("#tune-main");
  const where = d.live ? "this session" : `the session from ${esc(sessionName(d.session, d.label))}`;
  if (!d.versions.length) {
    main.innerHTML = `<p class="empty">No tune attached to ${where}. Pick your saved config on the left${d.live ? " and every lap from now on is linked to it" : ""}.</p>`;
    return;
  }
  const v = d.versions[tuneView.version - 1];
  const lapsTxt = (vv) => vv.laps.length ? (vv.laps.length === 1 ? `lap ${vv.laps[0]}` : `laps ${vv.laps[0]} to ${vv.laps[vv.laps.length - 1]}`) : (d.live ? "no laps yet" : "no laps");
  const changed = v.vars.filter((x) => x.changed).length;
  main.innerHTML = `
    <div class="tune-head"><h1>${esc(v.name)}</h1>
      <span class="sub">${esc(v.model)}, saved ${whenSaved(v.saved)}${d.live ? "" : `, in ${where}`}</span></div>
    ${d.file_changed && d.live ? `<div class="banner">This config has been re-saved in BeamNG since it was loaded. <button data-tune-refresh>Load new version</button></div>` : ""}
    ${v.meta_warning ? `<p class="hint">${esc(v.meta_warning)}</p>` : ""}
    ${v.attached_after ? `<p class="hint">Attached after the session, so it may not match what you actually drove.</p>` : ""}
    ${d.versions.length > 1 ? `<div class="versions" role="tablist" aria-label="Tune versions">${d.versions.map((x) => `<button role="tab" data-version="${x.version}" aria-selected="${x.version === tuneView.version}">Version ${x.version}, ${lapsTxt(x)}${x.best ? `, best ${fmtTime(x.best.time)}` : ""}</button>`).join("")}</div>` : `<p class="sub" style="margin:8px 0 0">Used for ${lapsTxt(v)}${v.best ? `, best ${fmtTime(v.best.time)}` : ""}.</p>`}
    ${v.changes.length ? `<h2 style="margin-top:14px">Changed from version ${v.version - 1}</h2><ul class="changes">${v.changes.map((c) => `<li>${esc(c.what)}: ${fmtVal(c.from, c.unit)}<span class="arrow">to</span><span class="to">${fmtVal(c.to, c.unit)}</span></li>`).join("")}</ul>` : ""}
    <div class="tune-cols">
      <div>
        <h2>Settings <span class="sub">${changed} of ${v.vars.length} changed from default</span></h2>
        <div class="setup-tools"><label><input type="checkbox" id="only-changed" ${tuneView.onlyChanged ? "checked" : ""}> Only show changed settings</label></div>
        ${setupTable(v)}
        <details class="parts"><summary>Parts that affect handling (${Object.keys(v.parts).length} of ${v.part_count})</summary>
          <table><tbody>${Object.entries(v.parts).map(([k, p]) => `<tr><td>${esc(k)}</td><td>${esc(p)}</td></tr>`).join("")}</tbody></table></details>
      </div>
      <div>
        <h2>Setup advice</h2>
        <p class="hint">Claude reads the latest version of this tune with your laps on it${d.versions.length > 1 ? ", and checks whether your last change helped" : ""}.</p>
        <div class="lap-review-actions"><button class="primary" data-tune-advice>${d.advice.length ? "Get new advice" : "Get setup advice"}</button><button data-tune-prompt>Copy prompt</button><span class="msg tune-msg" role="status"></span></div>
        <div class="review">${d.reviewing ? '<p class="running">Claude is looking at your setup</p>' : ""}${d.advice.map(reviewHtml).join('<div class="past-review"></div>') || (d.reviewing ? "" : '<p class="empty">No advice yet. Drive a few laps on this tune first for the best results.</p>')}</div>
      </div>
    </div>`;
}

/* ----------------------------------------------------------- settings -- */
function fillSettings() {
  const c = state.config, f = $("#settings");
  for (const el of f.elements) {
    if (!el.name) continue;
    const [a, b] = el.name.split(".");
    const val = b ? (c[a] || {})[b] : c[a];
    if (el.type === "checkbox") el.checked = !!val;
    else if (el.name !== "anthropic_api_key") el.value = val ?? "";
  }
  $("#key-state").textContent = c.api_key_from_env ? "Using the ANTHROPIC_API_KEY environment variable."
    : c.has_api_key ? "A key is saved. Leave blank to keep it." : "No key saved. Reviews fall back to copying the prompt.";
  $("#user-found").textContent = c.detected_user_folder ? `Found: ${c.detected_user_folder} (${c.detected_user_how})` : `Not found: ${c.detected_user_how}`;
  $("#install-found").textContent = c.detected_install ? `Found: ${c.detected_install}` : "Not found. Settings will show raw values without names or ranges.";
  $("#ports-note").textContent = `Listening for BeamNG on UDP ${c.listen_ip} ports ${(c.ports || []).join(" and ")}. Ports are changed in beamcoach_config.json and need a restart.`;
}
$("#settings").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = { driver: {} };
  for (const el of e.target.elements) {
    if (!el.name) continue;
    const [a, b] = el.name.split(".");
    const val = el.type === "checkbox" ? el.checked : el.value;
    if (b) { body[a] = body[a] || {}; body[a][b] = val; } else body[a] = val;
  }
  try {
    state.config = await api("POST", "/api/config", body);
    e.target.elements.anthropic_api_key.value = "";
    fillSettings(); say($("#settings-msg"), "Settings saved.");
  } catch (err) { say($("#settings-msg"), err.message, true); }
});

/* ----------------------------------------------------------------- app -- */
async function refreshApp(info) {
  try { info = info || await api("GET", "/api/app"); } catch (e) { return; }
  const u = info.update || {};
  $("#app-version").textContent = `BeamCoach ${info.version}`;
  const ready = u.state === "ready";
  const txt = !u.packaged ? "Running from source, so it doesn't update itself."
    : ({ checking: "Checking for updates", downloading: `Downloading version ${u.latest}`,
         up_to_date: `Up to date${u.checked_at ? ", checked " + whenSaved(u.checked_at) : ""}.`,
         ready: `Version ${u.latest} is downloaded. It installs the next time BeamCoach starts.`,
         error: `Couldn't check for updates: ${u.error}`, idle: "Checks for updates automatically." }[u.state] || "");
  $("#app-update").textContent = txt;
  $("#btn-check-update").hidden = !u.packaged;
  $("#btn-restart").hidden = !info.can_restart;
  $("#btn-restart").textContent = ready ? `Restart and update to ${u.latest}` : "Restart BeamCoach";
  $("#btn-quit").hidden = !info.can_quit;
  $("#app-data").textContent = `Your sessions, reviews and settings are stored in ${info.data_dir}.`;
  const m = info.mod || {};
  $("#app-mod").textContent = (m.message || "") + (m.path && !m.blocked && !m.live ? ` (${m.path})` : "");
  $("#update-banner").hidden = !ready || !info.can_restart;
  if (ready) $("#update-text").textContent = `BeamCoach ${u.latest} is ready. It installs next time you start BeamCoach, or now if you restart.`;
}

/* -------------------------------------------------------------- router -- */
function route() {
  const [tab, sid, lap] = (location.hash.replace(/^#/, "") || "live").split("/");
  const t = ["live", "sessions", "tune", "settings"].includes(tab) ? tab : "live";
  if (state.tab !== t) window.scrollTo(0, 0);
  state.tab = t;
  $$(".tab").forEach((s) => (s.hidden = s.id !== "tab-" + t));
  $$("nav a").forEach((a) => (a.dataset.tab === t ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current")));
  if (t === "live") queueLiveMap();
  if (t === "settings") { fillSettings(); refreshApp(); }
  if (t === "tune") {
    openTune(sid || null).then(loadConfigs).catch((e) => ($("#tune-main").innerHTML = `<p class="msg err">${esc(e.message)}</p>`));
  }
  if (t === "sessions") {
    loadSessionList().then((list) => {
      const target = sid || state.sessView.id || (list[0] && list[0].id);
      if (target) openSession(target, lap ? +lap : null).catch((e) => ($("#sess-detail").innerHTML = `<p class="msg err">${esc(e.message)}</p>`));
    });
  }
}
window.addEventListener("hashchange", route);

/* -------------------------------------------------------------- events -- */
document.addEventListener("click", async (e) => {
  const t = e.target.closest("button");
  if (!t) return;
  try {
    if (t.id === "btn-mark") {
      const r = await api("POST", "/api/mark"); say($("#live-msg"), r.message, !r.ok);
    } else if (t.id === "btn-new") {
      if (!confirm("Start a new session? The current one is saved and closed.")) return;
      await api("POST", "/api/new-session"); state.trail = []; await refreshState(); say($("#live-msg"), "New session started.");
    } else if (t.id === "btn-voice") {
      setVoice(!state.voice); if (state.voice) speak("Voice on");
    } else if (t.id === "btn-review-live") {
      const last = state.laps[state.laps.length - 1];
      await requestReview(state.session, last ? last.n : null, $("#live-msg"));
    } else if (t.dataset.review) {
      await requestReview(state.session, +t.dataset.review, $("#live-msg"));
    } else if (t.dataset.sid) {
      location.hash = "#sessions/" + t.dataset.sid;
    } else if (t.dataset.lap) {
      openLap(state.sessView.id, +t.dataset.lap);
    } else if (t.dataset.mode) {
      state.sessView.mode = t.dataset.mode;
      $$(".map-mode button").forEach((b) => b.setAttribute("aria-pressed", String(b === t))); redrawLap();
    } else if (t.hasAttribute("data-review-lap") || t.hasAttribute("data-runreview")) {
      const lap = t.hasAttribute("data-runreview") ? null : state.sessView.lap;
      await requestReview(state.sessView.id, lap, $(".lap-review-actions .msg"));
    } else if (t.id === "btn-check-update") {
      say($("#app-msg"), "Checking"); const info = await api("POST", "/api/app/check"); say($("#app-msg"), ""); refreshApp(info);
    } else if (t.id === "btn-restart" || t.id === "btn-update-restart") {
      await api("POST", "/api/app/restart"); document.body.innerHTML = '<main><p class="running">Restarting BeamCoach</p></main>';
      setTimeout(() => location.reload(), 6000);
    } else if (t.id === "btn-quit") {
      if (!confirm("Quit BeamCoach? Telemetry stops recording until you start it again.")) return;
      await api("POST", "/api/quit"); document.body.innerHTML = '<main><p class="empty">BeamCoach has quit. You can close this window.</p></main>';
    } else if (t.dataset.attachModel) {
      await api("POST", "/api/tune/attach", { session: tuneView.sid, model: t.dataset.attachModel, name: t.dataset.attachName });
      await openTune(tuneView.sid); if (tuneView.sid === state.session) refreshState();
    } else if (t.hasAttribute("data-tune-refresh")) {
      const r = await api("POST", "/api/tune/refresh", { session: tuneView.sid });
      await openTune(tuneView.sid); if (!r.changed) say($(".tune-msg"), "Re-saved with the same settings, nothing changed.");
    } else if (t.dataset.version) {
      tuneView.version = +t.dataset.version; renderTune();
    } else if (t.hasAttribute("data-tune-advice")) {
      await requestReview(tuneView.sid, null, $(".tune-msg"), "tune");
    } else if (t.hasAttribute("data-tune-prompt")) {
      const { prompt } = await api("GET", "/api/prompt?" + new URLSearchParams({ session: tuneView.sid, kind: "tune" }));
      try { await navigator.clipboard.writeText(prompt); say($(".tune-msg"), "Prompt copied. Paste it into a Claude chat."); }
      catch (err) { say($(".tune-msg"), "Your browser blocked the clipboard.", true); }
    } else if (t.hasAttribute("data-copy-prompt") || t.hasAttribute("data-runprompt")) {
      const q = new URLSearchParams({ session: state.sessView.id });
      if (t.hasAttribute("data-copy-prompt")) q.set("lap", state.sessView.lap);
      const { prompt } = await api("GET", "/api/prompt?" + q);
      const msg = $(".lap-review-actions .msg");
      try { await navigator.clipboard.writeText(prompt); say(msg, "Prompt copied. Paste it into a Claude chat."); }
      catch (err) { say(msg, "Your browser blocked the clipboard. Open the dashboard on localhost or over HTTPS to copy.", true); }
    }
  } catch (err) {
    say($("#live-msg"), err.message, true);
    const m = $(".lap-review-actions .msg"); if (m) say(m, err.message, true);
  }
});
document.addEventListener("change", (e) => {
  if (e.target.id === "only-changed") { tuneView.onlyChanged = e.target.checked; renderTune(); }
  if (e.target.id === "veh-select") { tuneView.model = e.target.value; renderCfgList(); }
});
document.addEventListener("mouseover", (e) => {
  if (state.tab !== "sessions") return;
  const tr = e.target.closest("table.corners tbody tr");
  const hl = tr ? +tr.dataset.t : null;
  if (hl !== state.sessView.hl) { state.sessView.hl = hl; redrawLap(); }
});
window.addEventListener("resize", () => { queueLiveMap(); redrawLap(); });

function connect() {
  const es = new EventSource("/api/events");
  es.addEventListener("live", (e) => onLive(JSON.parse(e.data)));
  es.addEventListener("lap", (e) => {
    const d = JSON.parse(e.data);
    if (d.session !== state.session) return;
    state.laps = d.laps; renderLaps();
    const l = d.lap, best = d.best_n === l.n && l.valid;
    speak(`Lap ${l.n}, ${spokenTime(l.time)}${best ? ", new best" : d.delta != null ? `, ${d.delta >= 0 ? "plus" : "minus"} ${Math.abs(d.delta).toFixed(1)}` : ""}`);
    refreshState();
  });
  es.addEventListener("mark", (e) => { state.mark = JSON.parse(e.data).mark; state.laps = []; state.trail = []; refreshState(); });
  es.addEventListener("session", () => refreshState());
  es.addEventListener("tune", (e) => {
    const d = JSON.parse(e.data);
    if (d.session === state.session) { refreshState(); say($("#live-msg"), d.message); if (d.changed) speak(`New tune from lap ${d.from_lap}`); }
    if (state.tab === "tune" && d.session === tuneView.sid) openTune(tuneView.sid);
  });
  es.addEventListener("review", (e) => {
    const r = JSON.parse(e.data);
    if (r.kind === "tune") {
      if (state.tab === "tune" && r.session === tuneView.sid) {
        if (r.state === "error") say($(".tune-msg"), r.error, true); else if (r.state === "done") openTune(tuneView.sid);
      }
      if (r.state === "done" && r.session === state.session && r.focus) { speak(r.focus); state.focus = r.focus; $("#focus").textContent = r.focus; $("#focus").hidden = false; }
      return;
    }
    if (r.session === state.session) { showLiveReview(r); if (r.state === "done" && r.focus) speak(r.focus); }
    const v = state.sessView;
    if (state.tab === "sessions" && r.session === v.id && r.lap != null && r.lap === v.lap && r.state === "done") openLap(v.id, v.lap);
    if (state.tab === "sessions" && r.session === v.id && r.lap == null && r.state === "done") openSession(v.id);
    if (r.state === "error" && state.tab === "sessions") { const m = $(".lap-review-actions .msg"); if (m) say(m, r.error, true); }
  });
  es.onerror = () => { ["#feed-ms", "#feed-og", "#feed-ext"].forEach(id => $(id).classList.remove("ok")); };
}

setVoice(recall("voice", false));
refreshApp(); setInterval(() => refreshApp(), 10 * 60 * 1000);
refreshState().then(route).catch((e) => say($("#live-msg"), "Can't reach the BeamCoach server: " + e.message, true));
connect();
