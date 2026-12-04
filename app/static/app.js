"use strict";
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const STATE_VI = {
  online: "trực tuyến", connecting: "đang kết nối", error: "lỗi – đang thử lại", disabled: "đã tắt", stopped: "dừng",
  running: "đang chạy", scheduled: "đã hẹn giờ", waiting: "chờ khung giờ", paused: "tạm dừng",
  completed: "hoàn tất", failed: "thất bại",
};
const MODE_VI = { snapshot: "Thủ công", interval: "Hẹn giờ", burst: "Chuỗi", stream: "Liên tục" };
let lastStatus = null;
let selectedActive = null;   // session id targeted by the Space key
let currentDetail = null;

// ------------------------------------------------------------------ helpers
async function api(path, opts = {}) {
  const o = { ...opts, headers: { "Content-Type": "application/json", ...(opts.headers || {}) } };
  if (o.body && typeof o.body !== "string") o.body = JSON.stringify(o.body);
  const r = await fetch(path, o);
  let data = null;
  try { data = await r.json(); } catch { /* empty body */ }
  if (!r.ok) throw new Error((data && data.detail) || `${r.status} ${r.statusText}`);
  return data;
}
function toast(msg, err = false) {
  const d = document.createElement("div");
  d.textContent = msg;
  if (err) d.className = "err";
  $("#toast").appendChild(d);
  setTimeout(() => d.remove(), err ? 7000 : 3500);
}
function ago(sec) {
  if (sec == null) return "-";
  if (sec < 1) return "vừa xong";
  if (sec < 90) return `${Math.round(sec)} giây trước`;
  if (sec < 5400) return `${Math.round(sec / 60)} phút trước`;
  return `${(sec / 3600).toFixed(1)} giờ trước`;
}
function fmtBytes(b) {
  if (!b) return "0 B";
  const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0;
  while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; }
  return `${b.toFixed(i ? 1 : 0)} ${u[i]}`;
}
function fmtTime(iso) { return iso ? iso.replace("T", " ").slice(0, 19) : "-"; }
function dur(s) { s = Math.round(s || 0); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60); return h ? `${h}h${String(m).padStart(2, "0")}m` : `${m}m${String(s % 60).padStart(2, "0")}s`; }

// --------------------------------------------------------------------- tabs
function showTab(name) {
  $$("#tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  $$(".tab").forEach((t) => t.classList.toggle("active", t.id === `tab-${name}`));
  location.hash = name;
  setStreams(name === "live");
  if (name === "data") loadSessions();
  if (name === "settings") loadSettings();
  if (name === "logs") loadLogs();
}
$$("#tabs button").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));

// ------------------------------------------------------------- live streams
const streams = { rgb: false, thermal: false };
function setStreams(on) {
  for (const n of ["rgb", "thermal"]) {
    const img = $(`#img-${n}`);
    if (on && !streams[n]) { img.src = `/stream/${n}.mjpg?t=${Date.now()}`; streams[n] = true; }
    if (!on && streams[n]) { img.src = ""; streams[n] = false; }
  }
}
for (const n of ["rgb", "thermal"]) {
  const img = $(`#img-${n}`);
  img.addEventListener("error", () => {      // server restarted / network blip -> reconnect
    if (!streams[n]) return;
    streams[n] = false;
    setTimeout(() => { if ($("#tab-live").classList.contains("active")) setStreams(true); }, 2000);
  });
}
document.addEventListener("visibilitychange", () => setStreams(!document.hidden && $("#tab-live").classList.contains("active")));

// ------------------------------------------------------------------- status
async function refresh() {
  let s;
  try { s = await api("/api/status"); }
  catch (e) { $("#chips").innerHTML = `<span class="chip"><span class="dot error"></span>Mất kết nối server</span>`; return; }
  lastStatus = s;
  renderChips(s);
  renderDevices(s);
  renderEnv(s);
  renderThermal(s);
  renderActive(s.sessions);
}
function renderChips(s) {
  const d = s.devices;
  const chip = (n, label) => `<span class="chip" title="${esc(d[n].last_error)}"><span class="dot ${d[n].state}"></span>${label}</span>`;
  const run = s.sessions.filter((x) => x.state.status === "running").length;
  $("#chips").innerHTML = chip("rgb", "RGB") + chip("thermal", "Nhiệt") + chip("env", "TH10S") +
    `<span class="chip">Đĩa trống ${s.disk.free_gb} GB</span>` +
    `<span class="chip"><span class="dot ${run ? "running" : "stopped"}"></span>${run} phiên đang ghi</span>` +
    (s.mail_configured ? "" : `<span class="chip" title="Cấu hình tại tab Cài đặt">✉ chưa cấu hình mail</span>`) +
    (s.simulate ? `<span class="chip"><span class="dot connecting"></span>MÔ PHỎNG</span>` : "");
}
function renderDevices(s) {
  const html = Object.values(s.devices).map((d) => {
    const info = Object.entries(d.info || {}).filter(([k]) => ["device", "port", "resolution", "serial", "fourcc", "calibrated"].includes(k))
      .map(([k, v]) => `${k}: ${esc(v)}`).join(" · ");
    return `<div class="dev"><span class="dot ${d.state}"></span>
      <div><b>${esc(d.label)}</b><div class="sub">${STATE_VI[d.state] || d.state}${d.state === "online" ? ` · ${d.fps} fps · dữ liệu ${ago(d.last_sample_age)}` : ""} · kết nối ${d.connects} lần</div>
      <div class="sub">${info}</div></div>
      <button class="ghost sm" onclick="restartDev('${d.name}')">↻</button>
      ${d.last_error && d.state !== "online" ? `<div class="err">${esc(d.last_error)}</div>` : ""}</div>`;
  }).join("");
  $("#device-list").innerHTML = html;
  for (const n of ["rgb", "thermal", "env"]) {
    const d = s.devices[n];
    const el = $(`#st-${n}`);
    el.innerHTML = `<span class="dot ${d.state}"></span> ${STATE_VI[d.state] || d.state}`;
    if (n !== "env") {
      const live = d.state === "online" && d.last_sample_age != null && d.last_sample_age < 5;
      $(`#ns-${n}`).classList.toggle("hidden", live);
      $(`#ns-${n}`).textContent = d.state === "error" ? `Lỗi: ${d.last_error || ""} – đang tự kết nối lại...` : (d.state === "disabled" ? "Đã tắt trong cài đặt" : "Đang kết nối...");
      $(`#meta-${n}`).textContent = d.state === "online" ? `${d.info.resolution || ""} · ${d.fps} fps` : "";
    }
  }
}
function renderThermal(s) {
  const m = s.thermal;
  if (!m) { $("#tstats").innerHTML = ""; return; }
  const c = (v, l) => `<div><b>${v != null ? v.toFixed(1) : "--"}</b> °C<small>${l}</small></div>`;
  $("#tstats").innerHTML = c(m.center_c, "Tâm") + c(m.max_c, "Max") + c(m.min_c, "Min") + c(m.mean_c, "Trung bình") +
    `<div style="grid-column:1/-1"><small>FPA ${m.fpa_c}°C · lens ${m.lens_c}°C · dải ${m.range} · ${m.calibrated ? "đã hiệu chuẩn" : "chưa có hiệu chuẩn nhà máy (xấp xỉ)"}</small></div>`;
}
let envHist = [];
let lastHistFetch = 0;
async function renderEnv(s) {
  const e = s.env;
  $("#env-t").textContent = e && e.temperature_c != null ? e.temperature_c.toFixed(1) : "--";
  $("#env-h").textContent = e && e.humidity_pct != null ? e.humidity_pct.toFixed(1) : "--";
  $("#env-age").textContent = e ? `Cập nhật ${ago(e.age_s)} · 60 phút gần nhất` : "";
  if (Date.now() - lastHistFetch > 10000) {
    lastHistFetch = Date.now();
    try { envHist = await api("/api/env/history?minutes=60"); } catch { /* keep old */ }
    drawEnv();
  }
}
function drawEnv() {
  const cv = $("#env-chart");
  const dpr = window.devicePixelRatio || 1;
  const W = cv.clientWidth, H = cv.clientHeight;
  cv.width = W * dpr; cv.height = H * dpr;
  const g = cv.getContext("2d");
  g.scale(dpr, dpr);
  g.clearRect(0, 0, W, H);
  if (envHist.length < 2) return;
  const t0 = envHist[0].ts, t1 = envHist[envHist.length - 1].ts;
  const line = (key, color) => {
    const vals = envHist.map((p) => p[key]).filter((v) => v != null);
    if (!vals.length) return;
    let lo = Math.min(...vals), hi = Math.max(...vals);
    if (hi - lo < 1) { lo -= 0.5; hi += 0.5; }
    g.strokeStyle = color; g.lineWidth = 1.5; g.beginPath();
    let first = true;
    for (const p of envHist) {
      if (p[key] == null) { first = true; continue; }
      const x = (p.ts - t0) / Math.max(1, t1 - t0) * (W - 4) + 2;
      const y = H - 4 - (p[key] - lo) / (hi - lo) * (H - 8);
      first ? g.moveTo(x, y) : g.lineTo(x, y); first = false;
    }
    g.stroke();
  };
  line("h", "#5aa4e6");
  line("t", "#f0a64a");
}

// ---------------------------------------------------------- active sessions
function sessionInfo(x) {
  const st = x.state;
  const parts = [`${MODE_VI[x.mode]}`, `${st.captures || 0} ${x.mode === "stream" ? "frame" : "lần chụp"}`];
  if (st.partial_captures) parts.push(`${st.partial_captures} thiếu nguồn`);
  if (st.failed_captures) parts.push(`${st.failed_captures} bỏ qua`);
  if (st.status === "running" && st.next_capture_at && x.mode !== "stream" && x.mode !== "snapshot") {
    const sec = (Date.parse(st.next_capture_at) - Date.now()) / 1000;
    parts.push(`lần tới sau ${Math.max(0, Math.round(sec))}s`);
  }
  if (st.status === "paused" && st.pause_reason) parts.push(`lý do: ${st.pause_reason === "low_disk" ? "hết dung lượng" : "người dùng"}`);
  if (st.status === "waiting") parts.push("ngoài khung giờ");
  if (st.active_s) parts.push(`đã ghi ${dur(st.active_s)}`);
  return parts.join(" · ");
}
function sessionButtons(x) {
  const st = x.state.status, id = esc(x.id);
  const b = [];
  if (x.mode !== "stream" && (st === "running" || st === "waiting")) {
    b.push(`<button class="primary sm" onclick="sAct('${id}','capture',event)">Chụp ngay</button>`);
    b.push(`<button class="sm" onclick="sAct('${id}','retake',event)" title="Xoá lần chụp cuối và chụp lại">Chụp lại</button>`);
  }
  if (["running", "waiting", "scheduled"].includes(st)) b.push(`<button class="sm" onclick="sAct('${id}','pause',event)">Tạm dừng</button>`);
  if (st === "paused") b.push(`<button class="sm" onclick="sAct('${id}','resume',event)">Tiếp tục</button>`);
  if (["running", "waiting", "scheduled", "paused"].includes(st)) b.push(`<button class="sm danger" onclick="sAct('${id}','stop',event)">Dừng</button>`);
  if (["stopped", "failed", "completed"].includes(st)) b.push(`<button class="sm" onclick="sAct('${id}','restart',event)" title="Tiếp tục ghi vào cùng thư mục">Chạy lại</button>`);
  return b.join("");
}
function renderActive(list) {
  const box = $("#active-sessions");
  if (!list.length) { box.innerHTML = `<p class="muted">Chưa có phiên nào đang chạy.</p>`; selectedActive = null; return; }
  if (!list.find((x) => x.id === selectedActive)) selectedActive = list[0].id;
  box.innerHTML = list.map((x) => `<div class="scard ${x.id === selectedActive ? "selected" : ""}" onclick="selectedActive='${esc(x.id)}';renderActive(lastStatus.sessions)">
    <div class="t"><span class="dot ${x.state.status}"></span><b>${esc(x.name || x.id)}</b><span class="badge">${STATE_VI[x.state.status] || x.state.status}</span></div>
    <div class="info">${esc(sessionInfo(x))}${x.label ? ` · nhãn <b>${esc(x.label)}</b>` : ""}</div>
    <div class="btns">${sessionButtons(x)}</div></div>`).join("");
}
async function sAct(id, action, ev) {
  if (ev) ev.stopPropagation();
  if (action === "stop" && !confirm("Dừng phiên này?")) return;
  if (action === "retake" && !confirm("Xoá lần chụp cuối cùng và chụp lại?")) return;
  try {
    await api(`/api/sessions/${encodeURIComponent(id)}/${action}`, { method: "POST" });
    toast({ capture: "Đã chụp", retake: "Đang chụp lại", pause: "Đã tạm dừng", resume: "Đã tiếp tục", stop: "Đã dừng", restart: "Đã chạy lại" }[action] || "OK");
    if (action === "capture" || action === "retake") { $("#img-rgb").classList.add("flash"); setTimeout(() => $("#img-rgb").classList.remove("flash"), 400); }
    refresh();
    if (currentDetail === id) openSession(id);
  } catch (e) { toast(e.message, true); }
}
document.addEventListener("keydown", (e) => {
  if (e.code !== "Space" || ["INPUT", "SELECT", "TEXTAREA", "BUTTON"].includes(document.activeElement.tagName)) return;
  if (!$("#tab-live").classList.contains("active") || !selectedActive) return;
  const x = lastStatus && lastStatus.sessions.find((s) => s.id === selectedActive);
  if (!x || x.mode === "stream") return;
  e.preventDefault();
  sAct(selectedActive, "capture");
});
async function restartDev(n) {
  try { await api(`/api/devices/${n}/restart`, { method: "POST" }); toast(`Đang kết nối lại ${n}...`); } catch (e) { toast(e.message, true); }
}
async function thermal(a) {
  try { await api(`/api/thermal/${a}`, { method: "POST" }); toast(a === "nuc" ? "Đang chạy NUC..." : "Đang hiệu chỉnh shutter..."); } catch (e) { toast(e.message, true); }
}

// -------------------------------------------------------------- new session
function updateFormVisibility() {
  const form = $("#new-form"), f = form.elements;
  const mode = f.mode.value;
  $$("[data-modes]", form).forEach((el) => { el.style.display = el.dataset.modes.split(" ").includes(mode) ? "" : "none"; });
  const st = f.stop_type.value;
  $$(".stopopt", form).forEach((el) => { el.style.display = el.dataset.stop === st ? "" : "none"; });
  const cnt = f.stop_type.querySelector('option[value="count"]');
  cnt.disabled = mode === "stream";
  if (mode === "stream" && st === "count") f.stop_type.value = "manual";
}
$("#new-form").addEventListener("change", updateFormVisibility);
updateFormVisibility();

async function createSession(ev) {
  ev.preventDefault();
  const f = ev.target.elements;
  const num = (n) => Number(f[n].value);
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
    msg.className = "msg ok"; msg.textContent = `Đã tạo phiên ${s.id}`;
    toast("Đã bắt đầu phiên " + (cfg.name || s.id));
    selectedActive = s.id;
    showTab("live");
    refresh();
  } catch (e) { msg.className = "msg err"; msg.textContent = e.message; }
  return false;
}

// ---------------------------------------------------------------- datasets
async function loadSessions() {
  try {
    const list = await api("/api/sessions");
    $("#session-list").innerHTML = list.length ? list.map((x) => `<div class="scard ${x.id === currentDetail ? "selected" : ""}" onclick="openSession('${esc(x.id)}')">
      <div class="t"><span class="dot ${x.state.status}"></span><b>${esc(x.name || x.id)}</b><span class="badge">${MODE_VI[x.mode]}</span></div>
      <div class="info">${esc(fmtTime(x.state.created_at))} · ${STATE_VI[x.state.status] || x.state.status} · ${x.state.captures || 0} ${x.mode === "stream" ? "frame" : "lần chụp"}${x.label ? " · " + esc(x.label) : ""}</div></div>`).join("")
      : `<p class="muted">Chưa có dữ liệu.</p>`;
  } catch (e) { toast(e.message, true); }
}
async function openSession(id) {
  currentDetail = id;
  loadSessions();
  const box = $("#session-detail");
  try {
    const [d, caps, evs] = await Promise.all([
      api(`/api/sessions/${encodeURIComponent(id)}`),
      api(`/api/sessions/${encodeURIComponent(id)}/captures?limit=48`),
      api(`/api/sessions/${encodeURIComponent(id)}/events?lines=200`),
    ]);
    const st = d.state, c = d.config;
    const srcs = Object.entries(c.sources).filter(([, v]) => v).map(([k]) => k).join(", ");
    const kv = (k, v) => `<div><small>${k}</small>${v}</div>`;
    const x = { id, mode: c.mode, state: st, name: c.name };
    const enc = encodeURIComponent(id);
    const thumb = (rel) => `/api/sessions/${enc}/thumb/${rel}`;
    const gal = caps.rows.map((r) => `<div class="cap"><div class="imgs">
        ${r.rgb_file ? `<a href="/api/sessions/${enc}/file/${r.rgb_file}" target="_blank"><img loading="lazy" src="${thumb(r.rgb_file)}"></a>` : `<div class="nosignal">no RGB</div>`}
        ${r.thermal_color_file || r.thermal_temp_file ? `<a href="/api/sessions/${enc}/file/${r.thermal_color_file || r.thermal_temp_file}" target="_blank"><img loading="lazy" src="${thumb(r.thermal_temp_file || r.thermal_color_file)}"></a>` : `<div class="nosignal">no thermal</div>`}
      </div><div class="c"><b>#${r.index}</b> ${esc(fmtTime(r.timestamp))} · ${esc(r.trigger)}${r.burst_id ? ` · chuỗi ${r.burst_id}/${r.burst_pos}` : ""}<br>
      ${r.thermal_center_c ? `nhiệt tâm ${r.thermal_center_c}°C (${r.thermal_min_c}–${r.thermal_max_c}) · ` : ""}${r.env_temperature_c ? `môi trường ${r.env_temperature_c}°C / ${r.env_humidity_pct}%` : ""}
      ${r.missing ? `<div class="miss">thiếu: ${esc(r.missing)}</div>` : ""}</div></div>`).join("");
    box.innerHTML = `<div class="panel-head"><span class="dot ${st.status}"></span><h3>${esc(c.name || id)}</h3><span class="badge">${STATE_VI[st.status] || st.status}</span>
        <div class="spacer"></div>${sessionButtons(x)}
        <a href="/api/sessions/${enc}/download.zip"><button class="sm">Tải ZIP</button></a>
        <a href="/api/sessions/${enc}/file/manifest.csv" target="_blank"><button class="sm ghost">manifest.csv</button></a>
        ${["running", "waiting", "scheduled", "paused"].includes(st.status) ? "" : `<button class="sm danger" onclick="delSession('${esc(id)}')">Xoá</button>`}</div>
      <div class="muted" style="font-size:12px">${esc(id)} · ${esc(c.notes || "")}</div>
      <div class="kv">${kv("Chế độ", MODE_VI[c.mode])}${kv("Nhãn", esc(c.label || "-"))}${kv("Nguồn", esc(srcs))}
        ${kv("Số lần chụp", st.captures || 0)}${kv("Thiếu nguồn / bỏ qua", `${st.partial_captures || 0} / ${st.failed_captures || 0}`)}
        ${kv("Bắt đầu", esc(fmtTime(st.started_at)))}${kv("Kết thúc", esc(fmtTime(st.ended_at)))}${kv("Thời gian ghi", dur(st.active_s))}
        ${kv("Dung lượng", fmtBytes(d.size_bytes))}${kv("Tự khôi phục", `${st.resumed || 0} lần`)}
        ${c.mode === "interval" || c.mode === "burst" ? kv("Chu kỳ", `${c.interval_s}s`) : ""}${st.end_reason ? kv("Lý do kết thúc", esc(st.end_reason)) : ""}</div>
      ${c.mode === "stream" ? `<p class="muted">Dữ liệu stream nằm trong thư mục <code>stream/</code> (rgb_frames.csv, thermal_frames.csv, chunk_*.npz, video .mkv). Tải ZIP để lấy toàn bộ.</p>` : ""}
      ${caps.total ? `<h3 style="margin:14px 0 8px">Lần chụp gần nhất (${caps.rows.length}/${caps.total})</h3><div class="gallery">${gal}</div>` : ""}
      <h3 style="margin:14px 0 8px">Sự kiện</h3><pre class="logbox" style="max-height:260px">${esc(evs.lines.slice().reverse().join("\n"))}</pre>`;
  } catch (e) { box.innerHTML = `<p class="msg err">${esc(e.message)}</p>`; }
}
async function delSession(id) {
  if (!confirm(`Xoá vĩnh viễn phiên ${id} và toàn bộ dữ liệu?`)) return;
  if (prompt("Gõ XOA để xác nhận") !== "XOA") return;
  try { await api(`/api/sessions/${encodeURIComponent(id)}`, { method: "DELETE" }); toast("Đã xoá"); currentDetail = null; $("#session-detail").innerHTML = ""; loadSessions(); }
  catch (e) { toast(e.message, true); }
}

// ---------------------------------------------------------------- settings
async function loadSettings() {
  try {
    const [s, hw, nt] = await Promise.all([api("/api/settings"), api("/api/hardware"), api("/api/notifications")]);
    const f = $("#settings-form");
    for (const el of $$("[name]", f)) {
      const [sec, key] = el.name.split(".");
      if (!s[sec] || !(key in s[sec])) continue;
      const v = s[sec][key];
      if (el.type === "checkbox") el.checked = !!v;
      else el.value = Array.isArray(v) ? v.join(", ") : v;
    }
    $("#pw-state").textContent = s.notify.password_set ? "App password: đã cấu hình trong file .env trên server." : "App password CHƯA được cấu hình (biến SMTP_PASSWORD trong .env).";
    $("#hw").textContent = "Camera (V4L2):\n" + hw.video.map((v) => `  ${v.path}  [${v.name}] index=${v.index} ${v.by_id || ""}`).join("\n") +
      "\n\nCổng serial:\n" + hw.serial.map((p) => "  " + p).join("\n");
    $("#notif-list").innerHTML = nt.length ? nt.map((n) => `<div class="${n.level}"><b>${esc(n.subject)}</b> · ${esc(fmtTime(n.time))} · <i>${esc(n.status)}</i></div>`).join("") : `<p class="muted">Chưa có.</p>`;
  } catch (e) { toast(e.message, true); }
}
async function saveSettings(ev) {
  ev.preventDefault();
  const patch = {};
  for (const el of $$("[name]", ev.target)) {
    const [sec, key] = el.name.split(".");
    if (!key) continue;
    patch[sec] = patch[sec] || {};
    let v = el.type === "checkbox" ? el.checked : el.value;
    if (el.type === "number" || ["rgb.rotate", "thermal.rotate", "thermal.palette", "env.baud"].includes(el.name)) v = Number(v);
    patch[sec][key] = v;
  }
  try { await api("/api/settings", { method: "PUT", body: patch }); $("#settings-msg").className = "msg ok"; $("#settings-msg").textContent = "Đã lưu – thiết bị đổi cấu hình sẽ tự kết nối lại."; }
  catch (e) { $("#settings-msg").className = "msg err"; $("#settings-msg").textContent = e.message; }
  return false;
}
async function testMail() {
  const m = $("#mail-msg");
  m.className = "msg"; m.textContent = "Đang gửi...";
  try { const r = await api("/api/notify/test", { method: "POST" }); m.className = "msg ok"; m.textContent = r.detail; }
  catch (e) { m.className = "msg err"; m.textContent = e.message; }
}

// --------------------------------------------------------------------- logs
async function loadLogs() {
  try { const r = await api("/api/logs?lines=400"); const b = $("#logbox"); b.textContent = r.lines.join("\n"); b.scrollTop = b.scrollHeight; }
  catch (e) { toast(e.message, true); }
}

// --------------------------------------------------------------------- boot
showTab((location.hash || "#live").slice(1) || "live");
refresh();
setInterval(refresh, 1000);
