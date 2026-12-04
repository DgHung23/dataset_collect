"use strict";
/* =====================================================================
   Fruit Dataset Collector - single-screen management console
   ===================================================================== */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const pad = (n, w = 2) => String(n).padStart(w, "0");

const STATE_VI = {
  online: "trực tuyến", connecting: "đang kết nối", error: "lỗi – đang thử lại", disabled: "đã tắt", stopped: "đã dừng",
  running: "đang ghi", scheduled: "đã hẹn giờ", waiting: "chờ khung giờ", paused: "tạm dừng", completed: "hoàn tất", failed: "thất bại",
};
const MODE_VI = { snapshot: "Thủ công", interval: "Hẹn giờ", burst: "Chuỗi", stream: "Liên tục" };
const WD = ["CN", "T2", "T3", "T4", "T5", "T6", "T7"];

let S = null;            // settings
let ST = null;           // last /api/status
let selectedActive = null;
let sessions = [];
let current = null;      // {id, detail, timeline}
let range = { start: null, end: null };
let galleryOrder = "desc";
let galleryOffset = 0;

// ------------------------------------------------------------------ helpers
async function api(path, opts = {}) {
  const o = { ...opts, headers: { "Content-Type": "application/json", ...(opts.headers || {}) } };
  if (o.body && typeof o.body !== "string") o.body = JSON.stringify(o.body);
  const r = await fetch(path, o);
  let data = null;
  try { data = await r.json(); } catch { /* no body */ }
  if (!r.ok) throw new Error((data && data.detail) || `${r.status} ${r.statusText}`);
  return data;
}
function toast(msg, err = false) {
  const d = document.createElement("div");
  d.textContent = msg;
  if (err) d.className = "err";
  $("#toast").appendChild(d);
  setTimeout(() => d.remove(), err ? 7000 : 3000);
}
const D = (ts) => new Date(ts * 1000);
const fmtClock = (ts, ms = false) => { const d = D(ts); return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}${ms ? "." + pad(d.getMilliseconds(), 3) : ""}`; };
const fmtDate = (ts) => { const d = D(ts); return `${WD[d.getDay()]} ${pad(d.getDate())}/${pad(d.getMonth() + 1)}/${d.getFullYear()}`; };
const fmtDT = (ts) => ts ? `${pad(D(ts).getDate())}/${pad(D(ts).getMonth() + 1)} ${fmtClock(ts)}` : "-";
function fmtDur(s) {
  s = Math.max(0, Math.round(s || 0));
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
  if (d) return `${d}n ${h}h${pad(m)}m`;
  if (h) return `${h}h${pad(m)}m`;
  return `${m}m${pad(x)}s`;
}
function ago(sec) {
  if (sec == null) return "-";
  if (sec < 1.5) return "vừa xong";
  if (sec < 90) return `${Math.round(sec)}s trước`;
  return `${fmtDur(sec)} trước`;
}
function fmtBytes(b) { if (!b) return "0 B"; const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0; while (b >= 1024 && i < 4) { b /= 1024; i++; } return `${b.toFixed(i ? 1 : 0)} ${u[i]}`; }
const isoTs = (iso) => iso ? Date.parse(iso) / 1000 : null;
const toInput = (ts) => { if (!ts) return ""; const d = D(ts); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`; };
const fromInput = (v) => v ? new Date(v).getTime() / 1000 : null;

// =================================================================== status
async function refresh() {
  let s;
  try { s = await api("/api/status"); }
  catch { $("#chips").innerHTML = `<span class="chip"><span class="dot error"></span>Mất kết nối tới server – đang thử lại</span>`; return; }
  ST = s;
  $("#clock").textContent = `${fmtDate(Date.now() / 1000)} · ${fmtClock(Date.now() / 1000)}`;
  renderChips(s); renderDevices(s); renderEnv(s); renderThermal(s); renderActive(s.sessions);
}
function renderChips(s) {
  const d = s.devices;
  const chip = (n, label) => `<span class="chip" title="${esc(d[n].last_error)}"><span class="dot ${d[n].state}"></span>${label}</span>`;
  const run = s.sessions.filter((x) => x.state.status === "running").length;
  $("#chips").innerHTML = chip("rgb", "RGB") + chip("thermal", "Nhiệt") + chip("env", "TH10S") +
    `<span class="chip"><span class="dot ${run ? "running" : "stopped"}"></span>${run} phiên đang ghi</span>` +
    `<span class="chip" title="${esc(s.disk.path)}">Đĩa trống ${s.disk.free_gb} GB</span>` +
    (s.mail_configured ? `<span class="chip">✉ email bật</span>` : `<span class="chip" title="Cấu hình trong ⚙">✉ chưa cấu hình</span>`) +
    (s.simulate ? `<span class="chip"><span class="dot connecting"></span>MÔ PHỎNG</span>` : "");
}
function renderDevices(s) {
  for (const n of ["rgb", "thermal", "env"]) {
    const d = s.devices[n];
    $(`#dot-${n}`).className = `dot ${d.state}`;
    const parts = [STATE_VI[d.state] || d.state];
    if (d.state === "online") {
      if (n !== "env") parts.push(d.info.resolution || "", `${d.fps} fps`);
      else parts.push(d.info.port ? d.info.port.split("/").pop().slice(0, 28) : "");
    }
    $(`#sub-${n}`).textContent = parts.filter(Boolean).join(" · ");
    $(`#sub-${n}`).title = d.last_error || "";
    if (n === "env") continue;
    const live = d.state === "online" && d.last_sample_age != null && d.last_sample_age < 5;
    const ns = $(`#ns-${n}`);
    ns.hidden = live;
    ns.textContent = d.state === "error" ? `Lỗi: ${d.last_error || ""}\nĐang tự kết nối lại (đã thử ${d.errors} lần)...`
      : d.state === "disabled" ? "Thiết bị đang tắt trong cấu hình" : "Đang kết nối...";
    $(`#ts-${n}`).textContent = d.last_sample_ts ? fmtClock(d.last_sample_ts, true) : "";
  }
}
function renderThermal(s) {
  const m = s.thermal;
  if (!m) { $("#tstats").innerHTML = ""; $("#colorbar").hidden = true; return; }
  $("#colorbar").hidden = false;
  $("#cb-max").textContent = m.color_max_c != null ? m.color_max_c.toFixed(1) : "";
  $("#cb-min").textContent = m.color_min_c != null ? m.color_min_c.toFixed(1) : "";
  const c = (v, l) => `<div><b>${v != null ? v.toFixed(1) : "--"}</b> °C<small>${l}</small></div>`;
  const ff = s.devices.thermal.flatfield || {};
  $("#tstats").innerHTML = c(m.center_c, "Tâm (○)") + c(m.max_c, "Max (+ trắng)") + c(m.min_c, "Min (+ xanh)") + c(m.mean_c, "Trung bình") +
    `<div class="wide">FPA ${m.fpa_c}°C · lens ${m.lens_c}°C · dải ${m.range} · ${m.calibrated ? "hiệu chuẩn nhà máy ✓" : "chưa hiệu chuẩn (xấp xỉ)"} · flat-field ${ff.active ? "✓" : "—"}${ff.collecting ? " (đang chụp...)" : ""}</div>`;
}

// ============================================================ live streams
const streams = { rgb: false, thermal: false };
function setStreams(on) {
  for (const n of ["rgb", "thermal"]) {
    const img = $(`#img-${n}`);
    if (on && !streams[n]) { img.src = `/stream/${n}.mjpg?t=${Date.now()}`; streams[n] = true; }
    if (!on && streams[n]) { img.removeAttribute("src"); streams[n] = false; }
  }
}
for (const n of ["rgb", "thermal"]) {
  $(`#img-${n}`).addEventListener("error", () => {
    if (!streams[n]) return;
    streams[n] = false;
    setTimeout(() => { if (!document.hidden) setStreams(true); }, 2000);
  });
}
document.addEventListener("visibilitychange", () => setStreams(!document.hidden));

// ==================================================================== env
let envMinutes = 60, envHist = [], envFetched = 0;
$$("#env-range button").forEach((b) => b.addEventListener("click", () => {
  $$("#env-range button").forEach((x) => x.classList.toggle("on", x === b));
  envMinutes = Number(b.dataset.m); envFetched = 0;
}));
async function renderEnv(s) {
  const e = s.env;
  $("#env-t").textContent = e && e.temperature_c != null ? e.temperature_c.toFixed(1) : "--";
  $("#env-h").textContent = e && e.humidity_pct != null ? e.humidity_pct.toFixed(1) : "--";
  if (e) $("#sub-env").textContent += ` · ${ago(e.age_s)}`;
  if (Date.now() - envFetched > 10000) {
    envFetched = Date.now();
    try { envHist = await api(`/api/env/history?minutes=${envMinutes}`); } catch { /* keep */ }
    drawEnv();
  }
}
function setupCanvas(cv) {
  const dpr = window.devicePixelRatio || 1, W = cv.clientWidth, H = cv.clientHeight;
  cv.width = W * dpr; cv.height = H * dpr;
  const g = cv.getContext("2d"); g.scale(dpr, dpr); g.clearRect(0, 0, W, H);
  return [g, W, H];
}
function drawLine(g, pts, x0, x1, y0, y1, color, t0, t1) {
  const vals = pts.map((p) => p[1]).filter((v) => v != null);
  if (vals.length < 2) return null;
  let lo = Math.min(...vals), hi = Math.max(...vals);
  if (hi - lo < 1) { const m = (hi + lo) / 2; lo = m - 0.5; hi = m + 0.5; }
  g.strokeStyle = color; g.lineWidth = 1.5; g.beginPath();
  let first = true, prevT = null;
  for (const [t, v] of pts) {
    if (v == null || (prevT && t - prevT > Math.max(120, (t1 - t0) / 60))) { first = true; }
    if (v == null) { prevT = t; continue; }
    const x = x0 + (t - t0) / Math.max(1, t1 - t0) * (x1 - x0);
    const y = y1 - (v - lo) / (hi - lo) * (y1 - y0);
    first ? g.moveTo(x, y) : g.lineTo(x, y); first = false; prevT = t;
  }
  g.stroke();
  return [lo, hi];
}
function drawEnv() {
  const [g, W, H] = setupCanvas($("#env-chart"));
  if (envHist.length < 2) { g.fillStyle = "#8a949d"; g.font = "12px system-ui"; g.fillText("Chưa đủ dữ liệu", 8, H / 2); return; }
  const t0 = envHist[0].ts, t1 = envHist[envHist.length - 1].ts;
  const rt = drawLine(g, envHist.map((p) => [p.ts, p.t]), 34, W - 34, 6, H - 18, "#f0a64a", t0, t1);
  const rh = drawLine(g, envHist.map((p) => [p.ts, p.h]), 34, W - 34, 6, H - 18, "#5aa4e6", t0, t1);
  g.font = "11px ui-monospace, Consolas, monospace";
  if (rt) { g.fillStyle = "#f0a64a"; g.fillText(rt[1].toFixed(1), 0, 14); g.fillText(rt[0].toFixed(1), 0, H - 20); }
  if (rh) { g.fillStyle = "#5aa4e6"; g.textAlign = "right"; g.fillText(rh[1].toFixed(0) + "%", W, 14); g.fillText(rh[0].toFixed(0) + "%", W, H - 20); g.textAlign = "left"; }
  g.fillStyle = "#8a949d"; g.fillText(fmtClock(t0).slice(0, 5), 34, H - 3); g.textAlign = "right"; g.fillText(fmtClock(t1).slice(0, 5), W - 34, H - 3); g.textAlign = "left";
}

// ======================================================= settings / config
let pending = {}, saveTimer = null;
function patchSetting(sec, key, val, quiet = false) {
  S[sec][key] = val;
  (pending[sec] = pending[sec] || {})[key] = val;
  clearTimeout(saveTimer);
  saveTimer = setTimeout(async () => {
    const p = pending; pending = {};
    try {
      S = await api("/api/settings", { method: "PUT", body: p });
      if (!quiet) $$(".saved-flag").forEach((el) => { el.textContent = "✓ đã áp dụng"; setTimeout(() => (el.textContent = ""), 1500); });
    } catch (e) { toast("Lưu cấu hình lỗi: " + e.message, true); }
  }, 300);
}
const PALETTES = [[0, "Iron"], [1, "Rainbow"], [2, "White hot"], [3, "Black hot"], [4, "Jet"], [5, "Inferno"]];
const ROT = [[0, "0°"], [90, "90°"], [180, "180°"], [270, "270°"]];

function F(type, sec, key, label, o = {}) { return { type, sec, key, label, ...o }; }
function fieldHTML(f) {
  const v = f.value !== undefined ? f.value : S[f.sec][f.key];
  const id = `f-${f.sec}-${f.key}`;
  const data = `data-sec="${f.sec}" data-key="${esc(f.key)}" data-type="${f.type}"`;
  const reset = f.def !== undefined ? `<button class="reset" title="Về mặc định (${f.def})" data-reset="${f.def}">↺</button>` : "";
  const hint = f.hint ? `<small>${f.hint}</small>` : "";
  const cls = `f${f.inactive ? " inactive" : ""}`;
  switch (f.type) {
    case "toggle":
      return `<label class="${cls} toggle"><input type="checkbox" id="${id}" ${data} ${v ? "checked" : ""}> ${f.label}</label>`;
    case "range":
      return `<div class="${cls}"><div class="lab"><span>${f.label}</span><span><output>${fmtVal(v, f)}</output> ${reset}</span></div>
        <input type="range" id="${id}" ${data} min="${f.min}" max="${f.max}" step="${f.step || 1}" value="${v}">${hint}</div>`;
    case "select":
      return `<label class="${cls}">${f.label}<select id="${id}" ${data}>${f.options.map(([k, l]) => `<option value="${esc(k)}" ${String(k) === String(v) ? "selected" : ""}>${esc(l)}</option>`).join("")}</select>${hint}</label>`;
    case "seg":
      return `<div class="${cls}"><span>${f.label}</span><div class="seg" ${data}>${f.options.map(([k, l]) => `<button type="button" data-v="${esc(k)}" class="${String(k) === String(v) ? "on" : ""}">${l}</button>`).join("")}</div>${hint}</div>`;
    case "number":
      return `<label class="${cls}">${f.label}<input type="number" id="${id}" ${data} value="${v ?? ""}" min="${f.min ?? ""}" max="${f.max ?? ""}" step="${f.step || "any"}">${hint}</label>`;
    default:
      return `<label class="${cls}">${f.label}<input id="${id}" ${data} value="${esc(Array.isArray(v) ? v.join(", ") : v ?? "")}" placeholder="${esc(f.ph || "")}">${hint}</label>`;
  }
}
function fmtVal(v, f) { return f.fmt ? f.fmt(Number(v)) : v; }
function castVal(el, type) {
  if (type === "toggle") return el.checked;
  if (type === "range" || type === "number") return Number(el.value);
  return el.value;
}
function bindFields(root, specs, onChange) {
  const byKey = {};
  specs.forEach((f) => (byKey[`${f.sec}.${f.key}`] = f));
  $$("[data-key]", root).forEach((el) => {
    const f = byKey[`${el.dataset.sec}.${el.dataset.key}`];
    if (!f) return;
    if (f.type === "seg") {
      $$("button", el).forEach((b) => b.addEventListener("click", () => {
        $$("button", el).forEach((x) => x.classList.toggle("on", x === b));
        const raw = b.dataset.v;
        onChange(f, isNaN(Number(raw)) ? raw : Number(raw));
      }));
      return;
    }
    const ev = f.type === "range" ? "input" : "change";
    el.addEventListener(ev, () => {
      const v = f.cast ? f.cast(el.value) : castVal(el, f.type);
      const out = el.parentElement.querySelector("output");
      if (out) out.textContent = fmtVal(v, f);
      onChange(f, v);
    });
    const rs = el.parentElement.querySelector("[data-reset]");
    if (rs) rs.addEventListener("click", (e) => { e.preventDefault(); el.value = rs.dataset.reset; el.dispatchEvent(new Event(ev)); });
  });
}
const defaultChange = (f, v) => patchSetting(f.sec, f.key, v);
const group = (title, fields, extra = "", note = "") =>
  `<div class="grp"><b>${title}</b>${note ? `<p>${note}</p>` : ""}<div class="fields">${fields.map(fieldHTML).join("")}</div>${extra}</div>`;

$$(".cfg-btn").forEach((b) => b.addEventListener("click", () => toggleCfg(b.dataset.cfg, b)));
function toggleCfg(dev, btn) {
  const box = $(`#cfg-${dev}`);
  const open = box.hidden;
  box.hidden = !open;
  btn.classList.toggle("on", open);
  if (open) ({ rgb: renderRgbCfg, thermal: renderThermalCfg, env: renderEnvCfg })[dev]();
}
const foot = (dev) => `<div class="cfg-foot"><span class="saved-flag saved"></span><div class="spacer"></div>
  <button class="ghost sm" onclick="toggleCfg('${dev}', document.querySelector('[data-cfg=${dev}]'))">Đóng</button></div>`;

// ---------------------------------------------------------------- RGB cfg
async function renderRgbCfg() {
  const box = $("#cfg-rgb");
  box.innerHTML = `<p class="muted">Đang đọc thông số camera...</p>`;
  let info = { controls: [], formats: [], error: "" };
  try { info = await api("/api/rgb/controls"); } catch (e) { toast(e.message, true); }
  const r = S.rgb;
  const fmt = info.formats.find((x) => x.fourcc === r.fourcc) || info.formats[0] || { sizes: [] };
  const sizes = fmt.sizes.map((z) => [`${z.w}x${z.h}`, `${z.w} × ${z.h}`]);
  const cur = fmt.sizes.find((z) => z.w === r.width && z.h === r.height);
  const fpsOpts = (cur ? cur.fps : [30, 25, 15, 10]).map((x) => [x, `${x} fps`]);
  const streamF = [
    F("toggle", "rgb", "enabled", "Bật camera"),
    F("select", "rgb", "_res", "Độ phân giải", { options: sizes.length ? sizes : [[`${r.width}x${r.height}`, `${r.width} × ${r.height}`]], value: `${r.width}x${r.height}` }),
    F("select", "rgb", "fps", "Tốc độ khung hình", { options: fpsOpts, cast: Number }),
    F("select", "rgb", "fourcc", "Định dạng", { options: (info.formats.length ? info.formats.map((x) => [x.fourcc, x.fourcc]) : [[r.fourcc, r.fourcc]]) }),
    F("seg", "rgb", "rotate", "Xoay", { options: ROT }),
    F("toggle", "rgb", "flip", "Lật ngang"),
  ];
  const saved = r.controls || {};
  const ctrlF = info.controls.map((c) => {
    const label = c.name.replace(/_/g, " ");
    const value = saved[c.name] !== undefined ? saved[c.name] : c.value;
    if (c.type === "menu") return F("select", "v4l2", c.name, label, { options: Object.entries(c.menu), value, cast: Number, inactive: c.inactive });
    if (c.type === "bool") return F("toggle", "v4l2", c.name, label, { value: !!value, inactive: c.inactive });
    return F("range", "v4l2", c.name, label, { min: c.min, max: c.max, step: c.step || 1, value, def: c.default, inactive: c.inactive });
  });
  const hasExp = info.controls.some((c) => c.name === "auto_exposure");
  const quick = `<div class="cfg-foot" style="margin-top:10px">
      ${hasExp ? `<button class="sm" onclick="rgbExposure(1)" title="Giữ nguyên phơi sáng → ảnh đồng nhất theo thời gian">🔒 Khoá phơi sáng</button>
      <button class="sm" onclick="rgbExposure(3)">Phơi sáng tự động</button>` : ""}
      <button class="sm ghost" onclick="rgbDefaults()">Về mặc định camera</button>
      ${info.error ? `<span class="msg err">${esc(info.error)}</span>` : ""}</div>`;
  box.innerHTML = group("Luồng hình", streamF, "", "Đổi độ phân giải / FPS / định dạng sẽ mở lại camera (~3 giây).") +
    (ctrlF.length ? group("Thông số ảnh (áp dụng trực tiếp)", ctrlF, quick,
      "Với dữ liệu theo thời gian, nên khoá phơi sáng & cân bằng trắng để màu/độ sáng không tự thay đổi trong ngày.") : "") + foot("rgb");
  window._rgbInfo = info;
  bindFields(box, [...streamF, ...ctrlF], (f, v) => {
    if (f.sec === "v4l2") {
      const c = { ...(S.rgb.controls || {}) };
      c[f.key] = typeof v === "boolean" ? (v ? 1 : 0) : v;
      patchSetting("rgb", "controls", c);
      if (f.key.startsWith("auto")) setTimeout(renderRgbCfg, 900);
    } else if (f.key === "_res") {
      const [w, h] = String(v).split("x").map(Number);
      patchSetting("rgb", "width", w); patchSetting("rgb", "height", h);
    } else patchSetting(f.sec, f.key, v);
  });
}
function rgbExposure(mode) {
  const c = { ...(S.rgb.controls || {}), auto_exposure: mode };
  if (mode === 1) {
    const e = (window._rgbInfo.controls || []).find((x) => x.name === "exposure_time_absolute");
    if (e && c.exposure_time_absolute === undefined) c.exposure_time_absolute = e.value;
  } else delete c.exposure_time_absolute;
  patchSetting("rgb", "controls", c);
  setTimeout(renderRgbCfg, 900);
}
function rgbDefaults() {
  const c = {};
  (window._rgbInfo.controls || []).forEach((x) => { if (x.default !== undefined) c[x.name] = x.default; });
  patchSetting("rgb", "controls", c);
  setTimeout(renderRgbCfg, 900);
}

// ------------------------------------------------------------ thermal cfg
function renderThermalCfg() {
  const box = $("#cfg-thermal");
  const t = S.thermal;
  const noise = [
    F("toggle", "thermal", "destripe", "Lọc sọc ngang / dọc"),
    F("range", "thermal", "destripe_strength", "Độ mạnh lọc sọc", { min: 0, max: 1.5, step: 0.1, def: 1.0, fmt: (v) => v.toFixed(1) }),
    F("range", "thermal", "avg_frames", "Trung bình theo thời gian", { min: 1, max: 16, step: 1, def: 4, fmt: (v) => v === 1 ? "tắt" : `${v} khung` }),
    F("range", "thermal", "tff_std", "Lọc thời gian (TFF hãng)", { min: 1, max: 60, step: 1, def: 5 }),
    F("range", "thermal", "spatial_sigma", "Làm mịn không gian", { min: 0, max: 1.5, step: 0.1, def: 0, fmt: (v) => v ? v.toFixed(1) : "tắt" }),
    F("toggle", "thermal", "flatfield", "Dùng bản đồ flat-field"),
  ];
  const ff = (ST && ST.devices.thermal.flatfield) || {};
  const ffx = `<div class="cfg-foot" style="margin-top:10px">
    <button class="sm" onclick="flatfield()" title="Hướng camera vào bề mặt nhiệt độ đồng đều (tường, tấm bìa) rồi bấm">📷 Chụp flat-field</button>
    <button class="sm ghost" onclick="thermal('flatfield_clear')">Xoá</button>
    <span>${ff.active ? "Đang dùng flat-field" : "Chưa có flat-field"}${ff.status ? ` · ${esc(ff.status)}` : ""}</span></div>`;
  const disp = [
    F("select", "thermal", "palette", "Bảng màu", { options: PALETTES, cast: Number }),
    F("seg", "thermal", "color_mode", "Thang màu", { options: [["auto", "Tự động"], ["fixed", "Cố định"]],
      hint: "Cố định → màu của ảnh lưu so sánh được theo thời gian" }),
    F("number", "thermal", "color_min", "Min (°C)", { step: 0.5, inactive: t.color_mode !== "fixed" }),
    F("number", "thermal", "color_max", "Max (°C)", { step: 0.5, inactive: t.color_mode !== "fixed" }),
  ];
  const fromNow = `<div class="cfg-foot" style="margin-top:10px"><button class="sm" onclick="colorFromFrame()">Lấy min/max từ khung hiện tại</button></div>`;
  const meas = [
    F("range", "thermal", "emissivity", "Độ phát xạ (emissivity)", { min: 0.5, max: 1, step: 0.01, def: 0.95, fmt: (v) => v.toFixed(2), hint: "Vỏ trái cây ≈ 0.95" }),
    F("toggle", "thermal", "auto_shutter", "Tự động shutter / NUC theo nhiệt độ cảm biến"),
    F("number", "thermal", "shutter_interval_s", "Shutter định kỳ (giây, 0 = tự động)", { min: 0, step: 10 }),
    F("seg", "thermal", "rotate", "Xoay", { options: ROT }),
    F("toggle", "thermal", "flip", "Lật ngang"),
    F("toggle", "thermal", "enabled", "Bật camera"),
  ];
  box.innerHTML = group("Giảm nhiễu", noise, ffx,
    "Nhiễu sọc là nhiễu đặc trưng của cảm biến vi nhiệt kế (microbolometer). Lọc sọc + trung bình 4 khung giảm sọc ~0.09 → <0.02 °C mà không làm mờ chi tiết. Raw Y16 luôn được lưu nguyên gốc.") +
    group("Hiển thị & màu ảnh lưu", disp, fromNow) + group("Đo & hiệu chỉnh", meas) + foot("thermal");
  bindFields(box, [...noise, ...disp, ...meas], (f, v) => {
    patchSetting(f.sec, f.key, v);
    if (f.key === "color_mode") setTimeout(renderThermalCfg, 50);
  });
}
async function flatfield() {
  if (!confirm("Hướng camera nhiệt vào một bề mặt có nhiệt độ đồng đều (tường, tấm bìa, nắp che) rồi bấm OK.\nCamera sẽ chụp ~2 giây để tạo bản đồ nhiễu cố định.")) return;
  await thermal("flatfield");
  setTimeout(() => { if (!$("#cfg-thermal").hidden) renderThermalCfg(); }, 5000);
}
function colorFromFrame() {
  if (!ST || !ST.thermal) return;
  patchSetting("thermal", "color_mode", "fixed");
  patchSetting("thermal", "color_min", Math.floor(ST.thermal.min_c));
  patchSetting("thermal", "color_max", Math.ceil(ST.thermal.max_c));
  setTimeout(renderThermalCfg, 50);
}

// ---------------------------------------------------------------- env cfg
function renderEnvCfg() {
  const f = [
    F("toggle", "env", "enabled", "Bật cảm biến"),
    F("number", "env", "poll_interval_s", "Chu kỳ đọc (giây)", { min: 0.5, step: 0.5 }),
    F("number", "env", "address", "Địa chỉ Modbus", { min: 1, max: 247 }),
    F("select", "env", "baud", "Baud", { options: [1200, 2400, 4800, 9600, 19200].map((x) => [x, x]), cast: Number }),
    F("text", "env", "port", "Cổng serial", { ph: "auto" }),
  ];
  const box = $("#cfg-env");
  box.innerHTML = group("Cảm biến TH10S (Modbus RTU)", f, "", "Đổi cổng / baud / địa chỉ sẽ kết nối lại cảm biến.") + foot("env");
  bindFields(box, f, defaultChange);
}

// ---------------------------------------------------------- device actions
async function restartDev(n) {
  try { await api(`/api/devices/${n}/restart`, { method: "POST" }); toast(`Đang kết nối lại ${n}...`); } catch (e) { toast(e.message, true); }
}
async function thermal(a) {
  const msg = { shutter: "Đang hiệu chỉnh shutter...", nuc: "Đang chạy NUC...", flatfield: "Đang chụp flat-field...", flatfield_clear: "Đã xoá flat-field" };
  try { await api(`/api/thermal/${a}`, { method: "POST" }); toast(msg[a] || a); } catch (e) { toast(e.message, true); }
}

// ======================================================== active sessions
function sessionInfo(x) {
  const st = x.state;
  const p = [MODE_VI[x.mode], `${st.captures || 0} ${x.mode === "stream" ? "frame" : "lần chụp"}`];
  if (st.partial_captures) p.push(`${st.partial_captures} thiếu nguồn`);
  if (st.failed_captures) p.push(`${st.failed_captures} bỏ qua`);
  if (st.status === "running" && st.next_capture_at && !["stream", "snapshot"].includes(x.mode))
    p.push(`lần tới ${Math.max(0, Math.round(isoTs(st.next_capture_at) - Date.now() / 1000))}s`);
  if (st.status === "paused" && st.pause_reason) p.push(st.pause_reason === "low_disk" ? "hết dung lượng" : "người dùng dừng");
  if (st.status === "waiting") p.push("ngoài khung giờ");
  if (st.status === "scheduled") p.push(`bắt đầu ${fmtDT(isoTs(x.start_at || st.start_at))}`);
  if (st.active_s) p.push(`đã ghi ${fmtDur(st.active_s)}`);
  return p.join(" · ");
}
function sessionButtons(x) {
  const st = x.state.status, id = esc(x.id), b = [];
  if (x.mode !== "stream" && (st === "running" || st === "waiting")) {
    b.push(`<button class="primary sm" onclick="sAct('${id}','capture',event)">Chụp ngay</button>`);
    b.push(`<button class="sm" onclick="sAct('${id}','retake',event)" title="Xoá lần chụp cuối và chụp lại">Chụp lại</button>`);
  }
  if (["running", "waiting", "scheduled"].includes(st)) b.push(`<button class="sm" onclick="sAct('${id}','pause',event)">Tạm dừng</button>`);
  if (st === "paused") b.push(`<button class="sm" onclick="sAct('${id}','resume',event)">Tiếp tục</button>`);
  if (["running", "waiting", "scheduled", "paused"].includes(st)) b.push(`<button class="sm danger" onclick="sAct('${id}','stop',event)">Dừng</button>`);
  if (["stopped", "failed", "completed"].includes(st)) b.push(`<button class="sm" onclick="sAct('${id}','restart',event)" title="Ghi tiếp vào cùng thư mục">Chạy lại</button>`);
  return b.join("");
}
function renderActive(list) {
  const box = $("#active-sessions");
  if (!list.length) { box.innerHTML = `<p class="muted" style="margin:4px 0">Chưa có phiên nào đang chạy.</p>`; selectedActive = null; return; }
  if (!list.find((x) => x.id === selectedActive)) selectedActive = list[0].id;
  box.innerHTML = list.map((x) => `<div class="scard ${x.id === selectedActive ? "selected" : ""}" onclick="selectedActive='${esc(x.id)}';renderActive(ST.sessions)">
    <div class="t"><span class="dot ${x.state.status}"></span><b>${esc(x.name || x.id)}</b><span class="badge">${STATE_VI[x.state.status] || x.state.status}</span>
      <div class="spacer"></div><button class="ghost sm" title="Xem dữ liệu" onclick="event.stopPropagation();openSession('${esc(x.id)}',true)">↓</button></div>
    <div class="info">${esc(sessionInfo(x))}${x.label ? ` · <b>${esc(x.label)}</b>` : ""}</div>
    <div class="btns">${sessionButtons(x)}</div></div>`).join("");
}
async function sAct(id, action, ev) {
  if (ev) ev.stopPropagation();
  if (action === "stop" && !confirm("Dừng phiên này?")) return;
  if (action === "retake" && !confirm("Xoá lần chụp cuối cùng và chụp lại?")) return;
  try {
    await api(`/api/sessions/${encodeURIComponent(id)}/${action}`, { method: "POST" });
    toast({ capture: "Đã chụp", retake: "Đang chụp lại", pause: "Đã tạm dừng", resume: "Đã tiếp tục", stop: "Đã dừng", restart: "Đã chạy lại" }[action] || "OK");
    if (action === "capture" || action === "retake") { $(".view").classList.add("flash"); setTimeout(() => $(".view").classList.remove("flash"), 400); }
    refresh(); loadSessions();
    if (current && current.id === id) setTimeout(() => openSession(id), 1200);
  } catch (e) { toast(e.message, true); }
}
document.addEventListener("keydown", (e) => {
  if (e.code !== "Space" || ["INPUT", "SELECT", "TEXTAREA", "BUTTON"].includes(document.activeElement.tagName)) return;
  if ($(".drawer.on") || !selectedActive) return;
  const x = ST && ST.sessions.find((s) => s.id === selectedActive);
  if (!x || x.mode === "stream") return;
  e.preventDefault();
  sAct(selectedActive, "capture");
});

// ================================================================ drawers
function openDrawer(name) {
  $$(".drawer").forEach((d) => d.classList.toggle("on", d.id === `drawer-${name}`));
  $("#scrim").classList.add("on");
  if (name === "system") renderSystem();
  if (name === "logs") loadLogs();
  if (name === "new") updateFormVisibility();
}
function closeDrawer() { $$(".drawer").forEach((d) => d.classList.remove("on")); $("#scrim").classList.remove("on"); }
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });

// ----------------------------------------------------------- new session
function updateFormVisibility() {
  const form = $("#new-form"), f = form.elements, mode = f.mode.value;
  $$("[data-modes]", form).forEach((el) => { el.style.display = el.dataset.modes.split(" ").includes(mode) ? "" : "none"; });
  const st = f.stop_type.value;
  $$(".stopopt", form).forEach((el) => { el.style.display = el.dataset.stop === st ? "" : "none"; });
  f.stop_type.querySelector('option[value="count"]').disabled = mode === "stream";
  if (mode === "stream" && st === "count") f.stop_type.value = "manual";
}
$("#new-form").addEventListener("change", updateFormVisibility);
async function createSession(ev) {
  ev.preventDefault();
  const f = ev.target.elements, num = (n) => Number(f[n].value);
  const cfg = {
    name: f.name.value.trim(), label: f.label.value.trim(), notes: f.notes.value.trim(),
    sources: { rgb: f.src_rgb.checked, thermal: f.src_thermal.checked, env: f.src_env.checked },
    mode: f.mode.value, interval_s: num("interval_s"), burst_count: num("burst_count"), burst_gap_ms: num("burst_gap_ms"),
    stream_fps: { rgb: num("fps_rgb"), thermal: num("fps_thermal") }, stream_rgb_format: f.stream_rgb_format.value,
    stream_thermal_color_video: f.stream_thermal_color_video.checked, segment_s: num("segment_s"),
    start_at: f.start_at.value || null,
    stop: { type: f.stop_type.value, duration_min: num("duration_min"), count: num("count"), until: f.until.value || null },
    window: { enabled: f.win_enabled.checked, start: f.win_start.value, end: f.win_end.value },
    rgb_format: f.rgb_format.value, jpg_quality: num("jpg_quality"), sync_tolerance_ms: num("sync_tolerance_ms"),
    env_log_interval_s: num("env_log_interval_s"), retries: num("retries"), require_all: f.require_all.checked,
    thermal_save: { temp_npy: f.th_temp.checked, raw_npy: f.th_raw.checked, color_png: f.th_color.checked },
  };
  const msg = $("#form-msg");
  try {
    const s = await api("/api/sessions", { method: "POST", body: cfg });
    msg.className = "msg ok"; msg.textContent = "";
    toast("Đã bắt đầu phiên " + (cfg.name || s.id));
    selectedActive = s.id; closeDrawer(); refresh(); loadSessions();
  } catch (e) { msg.className = "msg err"; msg.textContent = e.message; }
  return false;
}

// ------------------------------------------------------------ system cfg
async function renderSystem() {
  try { S = await api("/api/settings"); } catch (e) { toast(e.message, true); return; }
  const notify = [
    F("toggle", "notify", "enabled", "Gửi email thông báo"),
    F("text", "notify", "smtp_user", "Tài khoản Gmail gửi", { ph: "you@gmail.com" }),
    F("text", "notify", "recipients", "Người nhận (phân cách dấu phẩy)"),
    F("number", "notify", "device_down_grace_s", "Báo thiết bị lỗi sau (giây)", { min: 10 }),
    F("number", "notify", "repeat_after_min", "Lặp lại cảnh báo sau (phút)", { min: 1 }),
    F("toggle", "notify", "on_session_events", "Báo khi phiên bắt đầu / kết thúc"),
  ];
  const other = [
    F("number", "storage", "min_free_gb", "Tạm dừng phiên khi trống < (GB)", { step: 0.5 }),
    F("number", "storage", "warn_free_gb", "Cảnh báo khi trống < (GB)", { step: 1 }),
    F("number", "watchdog", "stale_s", "Không có dữ liệu sau (s) → kết nối lại", { min: 3 }),
    F("number", "watchdog", "exit_on_hang_s", "Thread treo sau (s) → khởi động lại dịch vụ", { min: 30 }),
    F("number", "ui", "preview_fps", "FPS xem trực tiếp", { min: 1, max: 30 }),
  ];
  const box = $("#system-form");
  box.innerHTML = group("Email (Gmail app password)", notify,
    `<div class="cfg-foot" style="margin-top:10px"><button class="sm" onclick="testMail()">Gửi email thử</button><span id="mail-msg" class="msg"></span></div>`,
    S.notify.password_set ? "App password đã cấu hình trong .env trên server." : "⚠ Chưa có SMTP_PASSWORD trong .env trên server.") +
    group("Lưu trữ, watchdog, giao diện", other) + `<div class="cfg-foot"><span class="saved-flag saved"></span></div>`;
  bindFields(box, [...notify, ...other], (f, v) => {
    if (f.key === "recipients") v = String(v).split(/[,;]/).map((x) => x.trim()).filter(Boolean);
    patchSetting(f.sec, f.key, v);
  });
  try {
    const [hw, nt] = await Promise.all([api("/api/hardware"), api("/api/notifications")]);
    $("#hw").textContent = "Camera (V4L2):\n" + hw.video.map((v) => `  ${v.path}  [${v.name}] index=${v.index}`).join("\n") +
      "\n\nCổng serial:\n" + hw.serial.map((p) => "  " + p).join("\n");
    $("#notif-list").innerHTML = nt.length ? nt.slice(0, 60).map((n) => `<div class="${n.level}"><b>${esc(n.subject)}</b><br>${esc(n.time.replace("T", " ").slice(0, 19))} · <i>${esc(n.status)}</i></div>`).join("") : `<p class="muted">Chưa có.</p>`;
  } catch { /* optional */ }
}
async function testMail() {
  const m = $("#mail-msg"); m.className = "msg"; m.textContent = "Đang gửi...";
  try { const r = await api("/api/notify/test", { method: "POST" }); m.className = "msg ok"; m.textContent = r.detail; }
  catch (e) { m.className = "msg err"; m.textContent = e.message; }
}
async function loadLogs() {
  try { const r = await api("/api/logs?lines=500"); const b = $("#logbox"); b.classList.add("tall"); b.textContent = r.lines.join("\n"); b.scrollTop = b.scrollHeight; }
  catch (e) { toast(e.message, true); }
}

// ================================================================ dataset
async function loadSessions() {
  try { sessions = await api("/api/sessions"); renderSessionList(); } catch (e) { toast(e.message, true); }
}
function renderSessionList() {
  const q = ($("#s-filter").value || "").toLowerCase();
  const list = sessions.filter((x) => !q || `${x.name} ${x.label} ${x.id}`.toLowerCase().includes(q));
  $("#session-list").innerHTML = list.length ? list.map((x) => {
    const st = x.state, t0 = isoTs(st.started_at || st.created_at), t1 = isoTs(st.ended_at);
    return `<div class="scard ${current && x.id === current.id ? "selected" : ""}" onclick="openSession('${esc(x.id)}')">
      <div class="t"><span class="dot ${st.status}"></span><b>${esc(x.name || x.id)}</b><div class="spacer"></div><span class="badge">${MODE_VI[x.mode]}</span></div>
      <div class="info">${t0 ? `${fmtDT(t0)} → ${t1 ? fmtDT(t1) : STATE_VI[st.status]}` : STATE_VI[st.status]}<br>
      ${st.captures || 0} ${x.mode === "stream" ? "frame" : "lần chụp"}${st.active_s ? ` · ${fmtDur(st.active_s)}` : ""}${x.label ? ` · ${esc(x.label)}` : ""}</div></div>`;
  }).join("") : `<p class="muted">Chưa có dữ liệu.</p>`;
}
async function openSession(id, scroll = false) {
  const changed = !current || current.id !== id;
  if (changed) { range = { start: null, end: null }; galleryOffset = 0; }
  current = { id };
  renderSessionList();
  if (scroll) $("#dataset").scrollIntoView({ behavior: "smooth" });
  const enc = encodeURIComponent(id);
  try {
    const [d, tl] = await Promise.all([api(`/api/sessions/${enc}`), api(`/api/sessions/${enc}/timeline?bins=300`)]);
    current = { id, d, tl };
    renderDetail();
  } catch (e) { $("#session-detail").innerHTML = `<p class="msg err">${esc(e.message)}</p>`; }
}
function renderDetail() {
  const { id, d, tl } = current, st = d.state, c = d.config, enc = encodeURIComponent(id);
  const srcs = Object.entries(c.sources).filter(([, v]) => v).map(([k]) => k).join(", ");
  const kv = (k, v) => `<div><small>${k}</small>${v}</div>`;
  const tz = st.timezone ? `UTC${st.timezone.utc_offset}` : "";
  $("#tzlabel").textContent = tz;
  const x = { id, mode: c.mode, state: st, name: c.name };
  const active = ["running", "waiting", "scheduled", "paused"].includes(st.status);
  $("#session-detail").innerHTML = `
    <div class="card-head"><span class="dot ${st.status}"></span><h3>${esc(c.name || id)}</h3><span class="badge">${STATE_VI[st.status] || st.status}</span>
      <div class="spacer"></div>${sessionButtons(x)}
      <a class="btn sm" href="/api/sessions/${enc}/download.zip">⤓ ZIP toàn bộ</a>
      <a class="btn sm ghost" href="/api/sessions/${enc}/file/README.txt" target="_blank">README</a>
      ${c.mode !== "stream" ? `<a class="btn sm ghost" href="/api/sessions/${enc}/file/manifest.csv" target="_blank">manifest.csv</a>` : ""}
      ${active ? "" : `<button class="sm danger ghost" onclick="delSession('${esc(id)}')">Xoá</button>`}</div>
    <div class="muted" style="font-size:12px">${esc(id)}${c.notes ? " · " + esc(c.notes) : ""}</div>
    <div class="kv">${kv("Chế độ", MODE_VI[c.mode] + (c.mode === "interval" || c.mode === "burst" ? ` · ${c.interval_s}s` : ""))}${kv("Nhãn", esc(c.label || "-"))}${kv("Nguồn", esc(srcs))}
      ${kv("Bắt đầu (t0)", fmtDT(st.t0_unix || isoTs(st.started_at)))}${kv("Kết thúc", st.ended_at ? fmtDT(isoTs(st.ended_at)) : (active ? "đang chạy" : "-"))}
      ${kv("Thời gian ghi", fmtDur(st.active_s))}${kv("Số lần chụp / frame", `${st.captures || 0}`)}
      ${kv("Thiếu nguồn / bỏ qua", `${st.partial_captures || 0} / ${st.failed_captures || 0}`)}${kv("Dung lượng", fmtBytes(d.size_bytes))}
      ${kv("Tự khôi phục", `${st.resumed || 0} lần`)}${st.end_reason ? kv("Lý do kết thúc", esc(st.end_reason)) : ""}</div>
    <div class="timeline-box">
      <div class="legend"><span><i style="background:var(--rgb)"></i>RGB (${tl.totals.rgb || 0})</span><span><i style="background:var(--th)"></i>Nhiệt (${tl.totals.thermal || 0})</span>
        <span><i style="background:var(--envt)"></i>Nhiệt độ môi trường</span><span><i style="background:var(--envh)"></i>Độ ẩm</span>
        <span><i style="background:var(--warn)"></i>Sự kiện</span><div class="spacer"></div><span>Kéo chuột trên dòng thời gian để chọn khoảng · click để bỏ chọn</span></div>
      <canvas id="timeline"></canvas>
      <div class="rangebar">Từ <input type="datetime-local" step="1" id="r-start"> đến <input type="datetime-local" step="1" id="r-end">
        <button class="sm" onclick="applyRangeInputs()">Lọc</button>
        <span class="seg"><button onclick="quickRange(3600)">1 giờ cuối</button><button onclick="quickRange(86400)">24 giờ cuối</button><button onclick="quickRange('today')">Hôm nay</button><button onclick="setRange(null,null)">Tất cả</button></span>
        <div class="spacer"></div><span id="range-info" class="muted"></span>
        <a class="btn sm primary" id="dl-range" href="#">⤓ ZIP khoảng đã chọn</a></div>
    </div>
    <div id="gallery-wrap"></div>
    <h4>Sự kiện</h4><pre class="logbox" id="ev-box"></pre>`;
  $("#ev-box").textContent = tl.events.slice().reverse().map((e) => `${fmtDT(e.ts)}  [${e.level}] ${e.msg}`).join("\n");
  setupTimeline();
  updateRangeUI();
  loadGallery(true);
}
function setRange(a, b) { range = { start: a, end: b }; updateRangeUI(); drawTimeline(); loadGallery(true); }
function quickRange(v) {
  const now = Date.now() / 1000;
  if (v === "today") { const d = new Date(); d.setHours(0, 0, 0, 0); setRange(d.getTime() / 1000, now); }
  else setRange(now - v, now);
}
function applyRangeInputs() { setRange(fromInput($("#r-start").value), fromInput($("#r-end").value)); }
function updateRangeUI() {
  if (!current || !$("#r-start")) return;
  $("#r-start").value = toInput(range.start); $("#r-end").value = toInput(range.end);
  const enc = encodeURIComponent(current.id);
  const q = [range.start ? `start=${range.start.toFixed(3)}` : "", range.end ? `end=${range.end.toFixed(3)}` : ""].filter(Boolean).join("&");
  const dl = $("#dl-range");
  dl.href = `/api/sessions/${enc}/download.zip${q ? "?" + q : ""}`;
  dl.textContent = q ? "⤓ ZIP khoảng đã chọn" : "⤓ ZIP toàn bộ";
  $("#range-info").textContent = range.start || range.end ? `${fmtDT(range.start)} → ${fmtDT(range.end)} (${fmtDur((range.end || Date.now() / 1000) - (range.start || current.tl.start))})` : "Toàn bộ phiên";
}

// -------------------------------------------------------------- timeline
const TL = { x0: 8, pad: 8 };
function tlX(t, W) { const tl = current.tl; return TL.x0 + (t - tl.start) / (tl.end - tl.start) * (W - TL.x0 - TL.pad); }
function tlT(x, W) { const tl = current.tl; return tl.start + (x - TL.x0) / (W - TL.x0 - TL.pad) * (tl.end - tl.start); }
function setupTimeline() {
  const cv = $("#timeline");
  let drag = null;
  const pos = (e) => e.clientX - cv.getBoundingClientRect().left;
  cv.onmousedown = (e) => { drag = { x: pos(e) }; };
  cv.onmousemove = (e) => {
    const W = cv.clientWidth, x = pos(e);
    if (drag) { drag.x2 = x; drawTimeline(drag); }
    showTip(e, tlT(x, W));
  };
  cv.onmouseleave = () => { $("#tip").hidden = true; };
  window.onmouseup = (e) => {
    if (!drag) return;
    const W = cv.clientWidth, x2 = drag.x2 ?? drag.x;
    if (Math.abs(x2 - drag.x) < 4) setRange(null, null);
    else { const a = tlT(Math.min(drag.x, x2), W), b = tlT(Math.max(drag.x, x2), W); setRange(Math.max(a, current.tl.start), Math.min(b, current.tl.end)); }
    drag = null;
  };
  drawTimeline();
}
function niceStep(span) {
  const steps = [60, 300, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 604800];
  return steps.find((s) => span / s <= 9) || 604800;
}
function drawTimeline(drag) {
  const cv = $("#timeline");
  if (!cv || !current) return;
  const [g, W, H] = setupCanvas(cv);
  const tl = current.tl, bins = tl.bins;
  const lanes = { ev: [0, 14], rgb: [18, 52], th: [56, 90], env: [96, 160], axis: [166, H] };
  // day backgrounds + midnight lines
  const d0 = new Date(tl.start * 1000); d0.setHours(0, 0, 0, 0);
  for (let t = d0.getTime() / 1000, i = 0; t < tl.end; t += 86400, i++) {
    const a = Math.max(tlX(t, W), TL.x0), b = Math.min(tlX(t + 86400, W), W - TL.pad);
    if (i % 2) { g.fillStyle = "#ffffff06"; g.fillRect(a, 0, b - a, lanes.env[1]); }
    if (t > tl.start) { g.strokeStyle = "#5a646e"; g.setLineDash([3, 3]); g.beginPath(); g.moveTo(a, 0); g.lineTo(a, lanes.axis[0]); g.stroke(); g.setLineDash([]);
      g.fillStyle = "#aab3bb"; g.font = "11px system-ui"; g.fillText(fmtDate(t), a + 3, lanes.env[0] + 10); }
  }
  // lane labels
  g.font = "10px system-ui"; g.fillStyle = "#6b757e";
  // counts lanes
  const lane = (counts, [y0, y1], color) => {
    if (!counts) return;
    const mx = Math.max(1, ...counts), bw = (W - TL.x0 - TL.pad) / bins;
    g.fillStyle = color;
    counts.forEach((c, i) => { if (!c) return; const h = Math.max(2, (c / mx) * (y1 - y0)); g.fillRect(TL.x0 + i * bw, y1 - h, Math.max(1, bw - 0.5), h); });
    g.strokeStyle = "#2a3138"; g.beginPath(); g.moveTo(TL.x0, y1 + 0.5); g.lineTo(W - TL.pad, y1 + 0.5); g.stroke();
  };
  lane(tl.counts.rgb, lanes.rgb, "#6fb7ff");
  lane(tl.counts.thermal, lanes.th, "#ff8a4c");
  g.fillStyle = "#6b757e"; g.fillText("RGB", TL.x0 + 2, lanes.rgb[0] + 9); g.fillText("Nhiệt", TL.x0 + 2, lanes.th[0] + 9);
  // env
  const xs = (pts, k) => pts.map((p) => [p[0], p[k]]);
  const map = (t) => tlX(t, W);
  const drawEnvLine = (pts, color) => {
    const vals = pts.map((p) => p[1]).filter((v) => v != null);
    if (vals.length < 2) return null;
    let lo = Math.min(...vals), hi = Math.max(...vals);
    if (hi - lo < 1) { const m = (hi + lo) / 2; lo = m - 0.5; hi = m + 0.5; }
    g.strokeStyle = color; g.lineWidth = 1.4; g.beginPath(); let first = true, prev = null;
    for (const [t, v] of pts) {
      if (v == null || (prev && t - prev > Math.max((tl.end - tl.start) / 80, 60))) first = true;
      prev = t; if (v == null) continue;
      const y = lanes.env[1] - (v - lo) / (hi - lo) * (lanes.env[1] - lanes.env[0] - 4);
      first ? g.moveTo(map(t), y) : g.lineTo(map(t), y); first = false;
    }
    g.stroke(); g.lineWidth = 1; return [lo, hi];
  };
  const rt = drawEnvLine(xs(tl.env, 1), "#f0a64a"), rh = drawEnvLine(xs(tl.env, 2), "#5aa4e6");
  g.font = "10px ui-monospace, Consolas, monospace";
  if (rt) { g.fillStyle = "#f0a64a"; g.fillText(`${rt[0].toFixed(1)}–${rt[1].toFixed(1)}°C`, TL.x0 + 2, lanes.env[1] - 2); }
  if (rh) { g.fillStyle = "#5aa4e6"; g.textAlign = "right"; g.fillText(`${rh[0].toFixed(0)}–${rh[1].toFixed(0)}%`, W - TL.pad - 2, lanes.env[1] - 2); g.textAlign = "left"; }
  // events
  for (const e of tl.events) {
    const x = map(e.ts);
    g.fillStyle = e.level === "error" ? "#e5604f" : e.level === "warning" ? "#e3b341" : "#5c6a76";
    g.fillRect(x - 1, lanes.ev[0], 2, lanes.ev[1]);
  }
  // capture ticks with missing sources
  for (const [t, , miss] of tl.ticks || []) if (miss) { g.fillStyle = "#e3b341"; g.fillRect(map(t) - 0.5, lanes.th[1] + 1, 1.5, 3); }
  // axis
  g.fillStyle = "#8a949d"; g.font = "11px system-ui"; g.strokeStyle = "#2a3138";
  const step = niceStep(tl.end - tl.start);
  const first = Math.ceil(tl.start / step) * step;
  const tzOff = new Date().getTimezoneOffset() * 60;
  for (let t = first + (step >= 86400 ? tzOff : 0); t <= tl.end; t += step) {
    const x = map(t);
    g.beginPath(); g.moveTo(x, lanes.axis[0]); g.lineTo(x, lanes.axis[0] + 4); g.stroke();
    const d = D(t);
    const label = step >= 86400 || (d.getHours() === 0 && d.getMinutes() === 0) ? `${pad(d.getDate())}/${pad(d.getMonth() + 1)}` : `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    g.fillText(label, x - 14, lanes.axis[0] + 16);
  }
  // now line
  if (tl.end >= Date.now() / 1000 - 5) { const x = map(Date.now() / 1000); g.strokeStyle = "#74c476"; g.beginPath(); g.moveTo(x, 0); g.lineTo(x, lanes.axis[0]); g.stroke(); }
  // selection
  let a = null, b = null;
  if (drag && drag.x2 != null) { a = Math.min(drag.x, drag.x2); b = Math.max(drag.x, drag.x2); }
  else if (range.start || range.end) { a = map(range.start || tl.start); b = map(range.end || tl.end); }
  if (a != null) {
    g.fillStyle = "#74c47622"; g.fillRect(a, 0, b - a, lanes.axis[0]);
    g.strokeStyle = "#74c476"; g.strokeRect(a + 0.5, 0.5, b - a - 1, lanes.axis[0] - 1);
  }
}
function showTip(e, t) {
  const tl = current.tl, tip = $("#tip");
  if (t < tl.start || t > tl.end) { tip.hidden = true; return; }
  const i = Math.min(tl.bins - 1, Math.floor((t - tl.start) / tl.bin_s));
  let near = null, best = Infinity;
  for (const p of tl.env) { const dd = Math.abs(p[0] - t); if (dd < best) { best = dd; near = p; } }
  const el = t - (current.d.state.t0_unix || tl.start);
  tip.textContent = `${fmtDate(t)} ${fmtClock(t)}\n+${fmtDur(el)} từ t0\n` +
    `RGB ${tl.counts.rgb ? tl.counts.rgb[i] : 0} · Nhiệt ${tl.counts.thermal ? tl.counts.thermal[i] : 0} (trong ${fmtDur(tl.bin_s)})` +
    (near && best < tl.bin_s * 3 ? `\nMôi trường ${near[1] ?? "-"}°C · ${near[2] ?? "-"}%` : "");
  tip.hidden = false;
  tip.style.left = `${Math.min(e.clientX + 14, innerWidth - 260)}px`; tip.style.top = `${e.clientY + 14}px`;
}

// --------------------------------------------------------------- gallery
async function loadGallery(reset) {
  const { id, d } = current;
  const wrap = $("#gallery-wrap");
  if (d.config.mode === "stream") {
    const tl = current.tl;
    wrap.innerHTML = `<p class="hint">Phiên ghi liên tục: ${tl.totals.rgb || 0} frame RGB, ${tl.totals.thermal || 0} frame nhiệt. Mỗi frame có thời gian chính xác trong
      <code>stream/rgb_frames.csv</code> và <code>stream/thermal_frames.csv</code>; file nằm theo thư mục ngày/giờ và tên có timestamp. Chọn khoảng thời gian trên dòng thời gian rồi tải ZIP để lấy đúng đoạn cần.</p>`;
    return;
  }
  if (reset) galleryOffset = 0;
  const enc = encodeURIComponent(id), limit = 60;
  const q = new URLSearchParams({ offset: galleryOffset, limit, order: galleryOrder });
  if (range.start) q.set("start", range.start); if (range.end) q.set("end", range.end);
  let res;
  try { res = await api(`/api/sessions/${enc}/captures?${q}`); } catch (e) { wrap.innerHTML = `<p class="msg err">${esc(e.message)}</p>`; return; }
  const thumb = (rel) => `/api/sessions/${enc}/thumb/${rel}`;
  const file = (rel) => `/api/sessions/${enc}/file/${rel}`;
  let html = "", lastDay = "", lastHour = "";
  if (!reset) { const prev = $("#gallery-wrap").dataset; lastDay = prev.lastDay || ""; lastHour = prev.lastHour || ""; }
  for (const r of res.rows) {
    const ts = Number(r.unix_ts), day = fmtDate(ts), hour = `${pad(D(ts).getHours())}:00`;
    if (day !== lastDay) { html += `</div><div class="day-h">${day}${r.day_index ? ` <small>· Ngày ${r.day_index} của phiên</small>` : ""}</div><div class="gallery">`; lastDay = day; lastHour = ""; }
    if (hour !== lastHour) { html += `</div><div class="hour-h">${hour} – ${pad(D(ts).getHours())}:59</div><div class="gallery">`; lastHour = hour; }
    const el = r.elapsed_s !== undefined && r.elapsed_s !== "" ? Number(r.elapsed_s) : null;
    html += `<div class="cap"><div class="imgs">
      ${r.rgb_file ? `<a href="${file(r.rgb_file)}" target="_blank"><img loading="lazy" src="${thumb(r.rgb_file)}"></a>` : `<div class="nosignal">không có RGB</div>`}
      ${r.thermal_temp_file || r.thermal_color_file ? `<a href="${file(r.thermal_color_file || r.thermal_temp_file)}" target="_blank"><img loading="lazy" src="${thumb(r.thermal_temp_file || r.thermal_color_file)}"></a>` : `<div class="nosignal">không có nhiệt</div>`}
      </div><div class="c"><span class="when">${fmtClock(ts, true)}</span>${el != null ? `<span class="el">+${fmtDur(el)}</span>` : ""}<br>
      #${r.index} · ${esc(r.trigger)}${r.burst_id ? ` · chuỗi ${r.burst_id}/${r.burst_pos}` : ""}${r.dt_prev_s ? ` · Δ${Number(r.dt_prev_s).toFixed(1)}s` : ""}<br>
      ${r.thermal_center_c ? `nhiệt tâm ${r.thermal_center_c}°C (${r.thermal_min_c}–${r.thermal_max_c})` : ""}${r.env_temperature_c ? ` · MT ${r.env_temperature_c}°C/${r.env_humidity_pct}%` : ""}
      ${r.missing ? `<div class="miss">thiếu: ${esc(r.missing)}</div>` : ""}</div></div>`;
  }
  const head = `<div class="card-head" style="margin-top:6px"><h3>Ảnh đã chụp</h3><span class="sub">${res.total} lần chụp${range.start || range.end ? " trong khoảng đã chọn" : ""}</span><div class="spacer"></div>
    <span class="seg"><button class="${galleryOrder === "desc" ? "on" : ""}" onclick="galleryOrder='desc';loadGallery(true)">Mới nhất trước</button><button class="${galleryOrder === "asc" ? "on" : ""}" onclick="galleryOrder='asc';loadGallery(true)">Theo thứ tự thời gian</button></span></div>`;
  const more = galleryOffset + limit < res.total ? `<p style="text-align:center"><button onclick="galleryOffset+=60;loadGallery(false)">Xem thêm (${res.total - galleryOffset - limit} còn lại)</button></p>` : "";
  if (reset) wrap.innerHTML = head + `<div id="gal-body"><div class="gallery">${html}</div></div>` + `<div id="gal-more">${more}</div>`;
  else { $("#gal-body").insertAdjacentHTML("beforeend", `<div class="gallery">${html}</div>`); $("#gal-more").innerHTML = more; }
  wrap.dataset.lastDay = lastDay; wrap.dataset.lastHour = lastHour;
  $$("#gal-body .gallery").forEach((gq) => { if (!gq.children.length) gq.remove(); });
  if (!res.total) $("#gal-body").innerHTML = `<p class="muted">Không có lần chụp nào${range.start || range.end ? " trong khoảng này" : ""}.</p>`;
}
async function delSession(id) {
  if (!confirm(`Xoá vĩnh viễn phiên ${id} và toàn bộ dữ liệu?`)) return;
  if (prompt("Gõ XOA để xác nhận") !== "XOA") return;
  try { await api(`/api/sessions/${encodeURIComponent(id)}`, { method: "DELETE" }); toast("Đã xoá"); current = null; $("#session-detail").innerHTML = ""; loadSessions(); }
  catch (e) { toast(e.message, true); }
}

// =================================================================== boot
(async function boot() {
  try { S = await api("/api/settings"); } catch { S = null; }
  setStreams(true);
  refresh();
  setInterval(refresh, 1000);
  await loadSessions();
  if (sessions.length) openSession(sessions[0].id);
  setInterval(() => { if (!document.hidden) loadSessions(); }, 15000);
  setInterval(async () => {   // keep the open timeline live for active sessions
    if (document.hidden || !current || !current.d) return;
    if (!["running", "waiting", "paused", "scheduled"].includes(current.d.state.status)) return;
    try {
      const enc = encodeURIComponent(current.id);
      const [d, tl] = await Promise.all([api(`/api/sessions/${enc}`), api(`/api/sessions/${enc}/timeline?bins=300`)]);
      current.d = d; current.tl = tl; drawTimeline();
      if (!range.start && !range.end && galleryOrder === "desc" && galleryOffset === 0) loadGallery(true);
    } catch { /* next time */ }
  }, 15000);
  window.addEventListener("resize", () => { drawEnv(); drawTimeline(); });
  const m = location.hash.match(/cfg-(rgb|thermal|env)/);   // deep link: #cfg-thermal opens that panel
  if (m) setTimeout(() => toggleCfg(m[1], document.querySelector(`[data-cfg=${m[1]}]`)), 500);
})();
