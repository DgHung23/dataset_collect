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
  if (cfgDev) $("#cfgpanel-dot").className = `dot ${s.devices[cfgDev].state}`;
  renderChips(s); renderDevices(s); renderEnv(s); renderThermal(s); renderActive(s.sessions);
  if ($("#drawer-system").classList.contains("on")) renderSyncStatus(s.sync);
}
function renderChips(s) {
  const d = s.devices;
  const chip = (n, label) => `<span class="chip" title="${esc(d[n].last_error)}"><span class="dot ${d[n].state}"></span>${label}</span>`;
  const run = s.sessions.filter((x) => x.state.status === "running").length;
  $("#chips").innerHTML = chip("rgb", "RGB") + chip("thermal", "Nhiệt") + chip("env", "TH10S") +
    `<span class="chip"><span class="dot ${run ? "running" : "stopped"}"></span>${run} phiên đang ghi</span>` +
    `<span class="chip" title="${esc(s.disk.path)}">Đĩa trống ${s.disk.free_gb} GB</span>` +
    (s.mail_configured ? `<span class="chip">✉ email bật</span>` : `<span class="chip" title="Cấu hình trong ⚙">✉ chưa cấu hình</span>`) +
    syncChip(s.sync) +
    (s.simulate ? `<span class="chip"><span class="dot connecting"></span>MÔ PHỎNG</span>` : "");
}

// ------------------------------------------------------------ drive sync
const SYNC_VI = {
  idle: "đã đồng bộ", pending: "chờ tải lên", uploading: "đang tải lên", offline: "không có mạng – đang chờ",
  disabled: "đã tắt", not_configured: "chưa kết nối tài khoản", auth_error: "cần cấp quyền lại", error: "lỗi – sẽ thử lại",
  no_rclone: "thiếu rclone", starting: "đang khởi động", rate_limited: "Google đang giới hạn tốc độ – sẽ thử lại",
};
const SYNC_DOT = {
  idle: "online", pending: "connecting", uploading: "running", offline: "stopped", disabled: "disabled",
  not_configured: "error", auth_error: "error", error: "error", no_rclone: "error", starting: "connecting",
  rate_limited: "connecting",
};
function syncText(y) {
  let t = SYNC_VI[y.state] || y.state;
  if (y.state === "uploading" && y.progress) t += ` ${y.progress.files_done}/${y.progress.files_total}`;
  else if (y.pending_files) t += ` · ${y.pending_files} file`;
  return t;
}
function syncChip(y) {
  if (!y) return "";
  const tip = `Google Drive (${y.remote}) – ${SYNC_VI[y.state] || y.state}` +
    (y.last_ok ? `\nĐồng bộ thành công lần cuối: ${y.last_ok.replace("T", " ").slice(0, 19)}` : "") +
    (y.last_error ? `\nLỗi gần nhất: ${y.last_error}` : "") + "\nNhấp để xem chi tiết / cấu hình";
  return `<span class="chip clickable" title="${esc(tip)}" onclick="openDrawer('system')"><span class="dot ${SYNC_DOT[y.state] || "connecting"}"></span>☁ Drive: ${esc(syncText(y))}</span>`;
}
const isoShort = (v) => v ? v.replace("T", " ").slice(0, 19) : "-";
function renderSyncStatus(y) {
  const box = $("#sync-status");
  if (!box || !y) return;
  const kv = (k, v) => `<div><small>${k}</small>${v}</div>`;
  const q = y.quota && y.quota.total ? `${fmtBytes(y.quota.free ?? (y.quota.total - y.quota.used))} trống / ${fmtBytes(y.quota.total)}` : "-";
  const pr = y.progress;
  box.innerHTML = `<div class="sync-state"><span class="dot ${SYNC_DOT[y.state] || "connecting"}"></span><b>${esc(syncText(y))}</b>
      <span class="muted">→ ${esc(y.remote)}</span></div>
    ${pr ? `<div class="sync-bar"><i style="width:${pr.files_total ? Math.round(100 * pr.files_done / pr.files_total) : 0}%"></i></div>
      <small class="muted">${pr.files_done}/${pr.files_total} file · ${fmtBytes(pr.bytes)} · ${fmtBytes(pr.speed)}/s</small>` : ""}
    <div class="kv">${kv("Mạng (Google)", y.online == null ? "-" : y.online ? "có mạng" : `mất mạng từ ${isoShort(y.offline_since).slice(11)}`)}
      ${kv("Chờ tải lên", `${y.pending_files} file · ${fmtBytes(y.pending_bytes)}${y.young_files ? ` (+${y.young_files} file đang ghi dở, tải sau)` : ""}`)}
      ${kv("Đã tải lên", `${y.uploaded_files} file · ${fmtBytes(y.uploaded_bytes)}`)}
      ${kv("Thành công lần cuối", isoShort(y.last_ok))}${kv("Lần tới", isoShort(y.next_run).slice(11) || "-")}
      ${kv("Dung lượng Drive", q)}</div>
    ${y.last_error ? `<p class="msg err">Lỗi gần nhất: ${esc(y.last_error)}</p>` : ""}
    ${y.state === "not_configured" || y.state === "auth_error" ? `<p class="msg err">Chưa có quyền truy cập Google Drive – kết nối tài khoản bên dưới.</p>` : ""}
    ${y.state === "rate_limited" ? `<p class="msg">Google tạm giới hạn số yêu cầu của OAuth client đang dùng (client chung của rclone rất đông người dùng). Dữ liệu không mất, sẽ tự thử lại sau vài phút. Dùng OAuth client riêng để hết hẳn (xem "Kết nối / đổi tài khoản Google").</p>` : ""}`;
  renderVerify(y.verify);
}
function renderVerify(v) {
  const box = $("#sync-verify");
  if (!box) return;
  if (!v) { box.innerHTML = ""; return; }
  if (v.running) { box.innerHTML = `<p class="muted">⏳ Đang liệt kê file trên Google Drive và so sánh với server (bắt đầu ${isoShort(v.started).slice(11)})...</p>`; return; }
  if (v.error) { box.innerHTML = `<p class="msg err">Kiểm tra lỗi (${isoShort(v.finished).slice(11)}): ${esc(v.error)}</p>`; return; }
  const pct = v.local_files ? (100 * v.synced / v.local_files) : 100;
  const full = v.synced === v.local_files;
  const rows = (v.sessions || []).map((x) => `<tr><td>${esc(x.id)}</td><td>${x.synced} / ${x.local}</td>
      <td>${x.synced === x.local ? "✓" : `<span class="warn">thiếu ${x.local - x.synced}</span>`}</td></tr>`).join("");
  box.innerHTML = `<div class="verify-head ${full ? "ok" : "warn"}"><b>${full ? "✓ Đã đồng bộ đầy đủ" : "Chưa đồng bộ đủ"}:
      ${v.synced} / ${v.local_files} file trên Drive (${pct.toFixed(pct >= 99.95 || pct === 0 ? 0 : 1)}%)</b>
      <small class="muted">kiểm tra lúc ${isoShort(v.finished)} · local ${fmtBytes(v.local_bytes)} · trên Drive ${v.drive_files} file</small></div>
    ${v.live_older ? `<small class="muted">${v.live_older} file CSV/log đang được ghi tiếp – Drive có bản cũ hơn, sẽ được cập nhật ở lần tải sau.</small><br>` : ""}
    ${v.missing || v.differ ? `<small>Chưa có trên Drive: ${v.missing + v.differ} file${v.not_yet ? ` – ${v.not_yet} file mới đang chờ lượt tải (bình thường)` : ""}${v.requeued ? ` – <b>${v.requeued} file đã từng tải nhưng không còn trên Drive → đã xếp tải lại ngay</b>` : ""}. Đang tải bù ngay bây giờ.</small>
      <pre class="mono verify-list">${(v.examples || []).map(esc).join("\n")}${v.missing + v.differ > (v.examples || []).length ? "\n..." : ""}</pre>` : ""}
    ${v.drive_only ? `<small class="muted">${v.drive_only} file chỉ có trên Drive (đã xoá trên server – Drive vẫn giữ bản sao).</small>` : ""}
    <table class="verify-table"><tr><th>Phiên</th><th>Đã có trên Drive</th><th></th></tr>${rows}</table>`;
}
async function syncVerify() {
  try {
    const r = await api("/api/sync/verify", { method: "POST" });
    if (!r.started) toast("Đang kiểm tra – đợi kết quả");
    renderSyncStatus(r);
    const poll = setInterval(async () => {
      try { const y = await api("/api/sync"); renderSyncStatus(y); if (!y.verify || !y.verify.running) clearInterval(poll); }
      catch { clearInterval(poll); }
    }, 2000);
  } catch (e) { toast(e.message, true); }
}
async function syncRun(full = false) {
  try { renderSyncStatus(await api(`/api/sync/run${full ? "?full=true" : ""}`, { method: "POST" })); toast(full ? "Đang so sánh lại toàn bộ với Drive" : "Đang đồng bộ"); }
  catch (e) { toast(e.message, true); }
}
async function syncToken() {
  const m = $("#sync-msg"); m.className = "msg"; m.textContent = "Đang kiểm tra với Google Drive...";
  try {
    const r = await api("/api/sync/token", { method: "POST", body: { token: $("#sync-token").value, client_id: $("#sync-cid").value, client_secret: $("#sync-csec").value } });
    $("#sync-token").value = "";
    m.className = "msg ok"; m.textContent = "Đã kết nối" + (r.quota && r.quota.total ? ` · Drive trống ${fmtBytes(r.quota.free)}` : "");
  } catch (e) { m.className = "msg err"; m.textContent = e.message; }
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
  const m = s.thermal, d = s.devices.thermal, cal = d.calibration || {}, al = s.thermal_alarm || {};
  $("#cal-badge").hidden = !cal.calibrating;
  $("#card-thermal").classList.toggle("alarm", !!al.active);
  if (!m) { $("#tstats").innerHTML = ""; $("#colorbar").hidden = true; return; }
  $("#colorbar").hidden = false;
  $("#cb-max").textContent = m.color_max_c != null ? m.color_max_c.toFixed(1) : "";
  $("#cb-min").textContent = m.color_min_c != null ? m.color_min_c.toFixed(1) : "";
  const c = (v, l, cls = "") => `<div class="${cls}"><b>${v != null ? v.toFixed(1) : "--"}</b> °C<small>${l}</small></div>`;
  const ff = d.flatfield || {};
  const extra = [];
  if (m.roi) extra.push(c(m.roi.mean_c, `ROI (${m.roi.min_c.toFixed(1)}–${m.roi.max_c.toFixed(1)})`, "roi"));
  (m.probes_c || []).forEach((v, i) => extra.push(c(v, `Điểm P${i + 1}`, "probe")));
  const alarm = al.active ? `<div class="wide alarm-line">⚠ Cảnh báo: ${esc(al.source)} = ${Number(al.value).toFixed(1)} °C ${al.kind === "high" ? "≥" : "≤"} ${al.limit} °C</div>` : "";
  $("#tstats").innerHTML = alarm + c(m.center_c, "Tâm (○)") + c(m.max_c, "Max (+ trắng)") + c(m.min_c, "Min (+ xanh)") + c(m.mean_c, "Trung bình") + extra.join("") +
    `<div class="wide">ε ${m.emissivity ?? "-"} · phản xạ ${m.ambient_c ?? "-"}°C (${m.ambient_src === "TH10S" ? "TH10S" : "tay"}) · FPA ${m.fpa_c}°C · dải ${m.range === "high" ? "cao" : "thấp"} · ${m.calibrated ? "hiệu chuẩn nhà máy ✓" : "chưa hiệu chuẩn (xấp xỉ)"} · flat-field ${ff.active ? "✓" : "—"}${ff.collecting ? " (đang chụp...)" : ""} · hiệu chuẩn: ${calText(cal)}</div>`;
  if (al.active && S && S.thermal.alarm_sound) beep();
  renderThermalLive();
  updateThermalChart();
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
  const tipText = f.tip || TIPS[`${f.sec}.${f.key}`] || "";
  const dt = tipText ? ` data-tip="${esc(tipText)}"` : "";
  switch (f.type) {
    case "toggle":
      return `<label class="${cls} toggle"${dt}><input type="checkbox" id="${id}" ${data} ${v ? "checked" : ""}> ${f.label}</label>`;
    case "range":
      return `<div class="${cls}"${dt}><div class="lab"><span>${f.label}</span><span><output>${fmtVal(v, f)}</output> ${reset}</span></div>
        <input type="range" id="${id}" ${data} min="${f.min}" max="${f.max}" step="${f.step || 1}" value="${v}">${hint}</div>`;
    case "select":
      return `<label class="${cls}"${dt}>${f.label}<select id="${id}" ${data}>${f.options.map(([k, l]) => `<option value="${esc(k)}" ${String(k) === String(v) ? "selected" : ""}>${esc(l)}</option>`).join("")}</select>${hint}</label>`;
    case "seg":
      return `<div class="${cls}"${dt}><span>${f.label}</span><div class="seg" ${data}>${f.options.map(([k, l]) => `<button type="button" data-v="${esc(k)}" class="${String(k) === String(v) ? "on" : ""}">${l}</button>`).join("")}</div>${hint}</div>`;
    case "number":
      return `<label class="${cls}"${dt}>${f.label}<input type="number" id="${id}" ${data} value="${v ?? ""}" min="${f.min ?? ""}" max="${f.max ?? ""}" step="${f.step || "any"}">${hint}</label>`;
    case "color":
      return `<label class="${cls}"${dt}>${f.label}<input type="color" id="${id}" ${data} value="${esc(v || "#00ff66")}">${hint}</label>`;
    default:
      return `<label class="${cls}"${dt}>${f.label}<input id="${id}" ${data} value="${esc(Array.isArray(v) ? v.join(", ") : v ?? "")}" placeholder="${esc(f.ph || "")}">${hint}</label>`;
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

// Config lives in a docked side panel (not inside the cards): the page shrinks next to it,
// the panel scrolls on its own, so the live preview stays in view while adjusting.
const CFG_TITLES = { rgb: "Camera RGB", thermal: "Camera nhiệt", env: "Cảm biến TH10S" };
const CFG_RENDER = () => ({ rgb: renderRgbCfg, thermal: renderThermalCfg, env: renderEnvCfg });
let cfgDev = null;
$$(".cfg-btn").forEach((b) => b.addEventListener("click", () => toggleCfg(b.dataset.cfg)));
$$("#cfgpanel-tabs button").forEach((b) => b.addEventListener("click", () => openCfg(b.dataset.dev)));
function toggleCfg(dev) { if (cfgDev === dev) closeCfg(); else openCfg(dev); }
function openCfg(dev) {
  cfgDev = dev;
  const panel = $("#cfgpanel");
  ["rgb", "thermal", "env"].forEach((d) => {
    $(`#cfg-${d}`).hidden = d !== dev;
    const card = $(`#card-${d}`);
    if (card) card.classList.toggle("configuring", d === dev);
  });
  $$(".cfg-btn").forEach((x) => x.classList.toggle("on", x.dataset.cfg === dev));
  $$("#cfgpanel-tabs button").forEach((x) => x.classList.toggle("on", x.dataset.dev === dev));
  $("#cfgpanel-title").textContent = CFG_TITLES[dev];
  if (ST) $("#cfgpanel-dot").className = `dot ${ST.devices[dev].state}`;
  panel.classList.add("on"); panel.setAttribute("aria-hidden", "false");
  document.body.classList.add("cfg-open");
  CFG_RENDER()[dev]();
  $(".cfgpanel-body").scrollTop = 0;
  setTimeout(() => {      // layout changed: redraw canvases and bring the device into view
    drawEnv(); drawThermalChart(); drawTimeline();
    const card = $(`#card-${dev}`), r = card.getBoundingClientRect();
    const top = $(".topbar").offsetHeight + 10;
    if (r.top < top || r.top > innerHeight * 0.45) window.scrollTo({ top: window.scrollY + r.top - top, behavior: "smooth" });
  }, 260);
}
function closeCfg() {
  if (!cfgDev) return;
  cfgDev = null;
  $("#cfgpanel").classList.remove("on"); $("#cfgpanel").setAttribute("aria-hidden", "true");
  document.body.classList.remove("cfg-open");
  ["rgb", "thermal", "env"].forEach((d) => { $(`#cfg-${d}`).hidden = true; $(`#card-${d}`).classList.remove("configuring"); });
  $$(".cfg-btn").forEach((x) => x.classList.remove("on"));
  setTimeout(() => { drawEnv(); drawThermalChart(); drawTimeline(); }, 260);
}
(function panelResize() {
  const w = Number(localStorage.getItem("cfgpanel-w")) || 460;
  document.documentElement.style.setProperty("--cfgw", `${w}px`);
  let drag = false;
  $("#cfgpanel-grip").addEventListener("mousedown", (e) => { drag = true; e.preventDefault(); document.body.classList.add("resizing"); });
  window.addEventListener("mousemove", (e) => {
    if (!drag) return;
    const nw = Math.round(Math.min(Math.max(innerWidth - e.clientX, 340), innerWidth * 0.6));
    document.documentElement.style.setProperty("--cfgw", `${nw}px`);
  });
  window.addEventListener("mouseup", () => {
    if (!drag) return;
    drag = false; document.body.classList.remove("resizing");
    localStorage.setItem("cfgpanel-w", parseInt(getComputedStyle(document.documentElement).getPropertyValue("--cfgw")));
    drawEnv(); drawThermalChart(); drawTimeline();
  });
})();
const foot = () => "";
function syncTopbar() { document.documentElement.style.setProperty("--toph", `${$(".topbar").offsetHeight}px`); }
window.addEventListener("resize", syncTopbar);
syncTopbar();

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
    return F("range", "v4l2", c.name, label, { min: c.min, max: c.max, step: c.step || 1, value, def: c.default, inactive: c.inactive,
      tip: TIPS[`v4l2.${c.name}`] || `Thông số '${c.name}' của webcam (${c.min}…${c.max}, mặc định ${c.default}). Áp dụng ngay.` });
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
// Options modelled on the reference UTi120 web viewer (collect_dataset/uti120/web):
// emissivity presets + reflected temperature, brightness / contrast, overlays, probe points,
// ROI, isotherm, temperature alarm, calibration interval with countdown.
const EMISS_PRESETS = [
  ["", "Tuỳ chỉnh"], ["0.95", "Trái cây / rau củ (vỏ) ≈ 0.95"], ["0.96", "Lá cây ≈ 0.96"], ["0.95|w", "Nước 0.95"],
  ["0.98", "Da người 0.98"], ["0.97", "Băng / tuyết 0.97"], ["0.95|c", "Bê tông 0.95"], ["0.93", "Gạch đỏ / giấy 0.93"],
  ["0.90", "Gỗ bào / vải 0.90"], ["0.92", "Kính / đất 0.92"], ["0.95|r", "Cao su / nhựa đen 0.95"], ["0.94", "Sơn mờ 0.94"],
  ["0.79", "Thép oxy hoá 0.79"], ["0.77", "Nhôm anod hoá 0.77"], ["0.65", "Đồng oxy hoá 0.65"], ["0.59", "Thép không gỉ 0.59"],
  ["0.10", "Kim loại bóng 0.10"],
];
const CAL_OPTS = [[0, "Chỉ khi cảm biến trôi nhiệt"], [60, "Mỗi 1 phút (mặc định)"], [120, "Mỗi 2 phút"], [300, "Mỗi 5 phút"], [600, "Mỗi 10 phút"]];
const IMAGE_DEFAULTS = { brightness: 0, contrast: 128, palette: 5, color_mode: "auto", smooth_view: true };

function cgroup(id, title, fields, extra = "", note = "") {
  const open = localStorage.getItem("grp-" + id) !== "0";
  return `<details class="grp" data-grp="${id}" ${open ? "open" : ""}><summary>${title}</summary>${note ? `<p>${note}</p>` : ""}
    ${fields.length ? `<div class="fields">${fields.map(fieldHTML).join("")}</div>` : ""}${extra}</details>`;
}
const numOrNull = (v) => (v === "" || v == null ? null : Number(v));

function renderThermalCfg() {
  const box = $("#cfg-thermal");
  const t = S.thermal, m = (ST && ST.thermal) || {};
  const presetVal = (EMISS_PRESETS.find(([k]) => k && Number(k.split("|")[0]) === t.emissivity) || [""])[0];
  const meas = [
    F("select", "thermal", "_preset", "Vật liệu (hệ số phát xạ)", { options: EMISS_PRESETS, value: presetVal }),
    F("range", "thermal", "emissivity", "Phát xạ ε", { min: 0.1, max: 1, step: 0.01, def: 0.95, fmt: (v) => v.toFixed(2) }),
    F("seg", "thermal", "ambient_mode", "Nhiệt độ phản xạ / môi trường", { options: [["env", "Từ TH10S"], ["manual", "Nhập tay"]],
      hint: m.ambient_c != null ? `Đang dùng ${m.ambient_c} °C (${m.ambient_src === "TH10S" ? "cảm biến TH10S" : "nhập tay"})` : "" }),
    F("number", "thermal", "ambient_temp", "Nhiệt độ nhập tay (°C)", { step: 0.5, inactive: t.ambient_mode === "env" }),
  ];
  const noise = [
    F("toggle", "thermal", "destripe", "Lọc sọc ngang / dọc"),
    F("range", "thermal", "destripe_strength", "Độ mạnh lọc sọc", { min: 0, max: 1.5, step: 0.1, def: 1.0, fmt: (v) => v.toFixed(1) }),
    F("range", "thermal", "avg_frames", "Trung bình theo thời gian", { min: 1, max: 16, step: 1, def: 4, fmt: (v) => v === 1 ? "tắt" : `${v} khung` }),
    F("range", "thermal", "tff_std", "Lọc nhiễu thời gian (TFF hãng)", { min: 1, max: 200, step: 1, def: 5,
      hint: "Cao → mịn hơn với cảnh tĩnh, vật chuyển động có thể bị nhoè" }),
    F("range", "thermal", "spatial_sigma", "Làm mịn không gian", { min: 0, max: 1.5, step: 0.1, def: 0, fmt: (v) => v ? v.toFixed(1) : "tắt" }),
    F("toggle", "thermal", "flatfield", "Dùng bản đồ flat-field"),
  ];
  const ff = (ST && ST.devices.thermal.flatfield) || {};
  const ffx = `<div class="cfg-foot" style="margin-top:10px">
    <button class="sm" onclick="flatfield()" title="Hướng camera vào bề mặt nhiệt độ đồng đều (tường, tấm bìa) rồi bấm">📷 Chụp flat-field</button>
    <button class="sm ghost" onclick="thermal('flatfield_clear')">Xoá</button>
    <span>${ff.active ? "Đang dùng flat-field" : "Chưa có flat-field"}${ff.status ? ` · ${esc(ff.status)}` : ""}</span></div>`;
  const image = [
    F("select", "thermal", "palette", "Bảng màu", { options: PALETTES, cast: Number }),
    F("range", "thermal", "brightness", "Độ sáng", { min: -20, max: 20, step: 1, def: 0 }),
    F("range", "thermal", "contrast", "Độ tương phản", { min: 64, max: 255, step: 1, def: 128 }),
    F("seg", "thermal", "color_mode", "Dải màu", { options: [["auto", "Tự động"], ["fixed", "Cố định"]],
      hint: "Cố định → màu của ảnh lưu so sánh được theo thời gian" }),
    F("number", "thermal", "color_min", "Min (°C)", { step: 0.5, inactive: t.color_mode !== "fixed" }),
    F("number", "thermal", "color_max", "Max (°C)", { step: 0.5, inactive: t.color_mode !== "fixed" }),
    F("seg", "thermal", "rotate", "Xoay", { options: ROT }),
    F("toggle", "thermal", "flip", "Lật ngang"),
    F("toggle", "thermal", "smooth_view", "Làm mịn ảnh xem trực tiếp (nội suy)"),
  ];
  const imgx = `<div class="cfg-foot" style="margin-top:10px"><button class="sm" onclick="colorFromFrame()">🔒 Khoá dải màu hiện tại</button>
    <button class="sm ghost" onclick="thermalImageDefaults()">Khôi phục mặc định hình ảnh</button></div>`;
  const ov = [
    F("toggle", "thermal", "ov_center", "Tâm ngắm (○)"),
    F("toggle", "thermal", "ov_extremes", "Điểm nóng / lạnh nhất (+)"),
  ];
  const ovx = `<div id="th-probes" class="probes"></div>
    <div class="cfg-foot" style="margin-top:8px"><button class="sm ghost" onclick="clearProbes()">Xoá mọi điểm đo</button>
    <button class="sm ghost" onclick="clearRoi()">Xoá vùng ROI</button></div>`;
  const iso = [
    F("toggle", "thermal", "iso_enabled", "Bật tô vùng theo ngưỡng"),
    F("seg", "thermal", "iso_mode", "Tô vùng", { options: [["above", "Trên ngưỡng"], ["below", "Dưới ngưỡng"]] }),
    F("number", "thermal", "iso_threshold", "Ngưỡng (°C)", { step: 0.5 }),
    F("color", "thermal", "iso_color", "Màu tô"),
  ];
  const nProbes = (t.probes || []).length;
  const alarmSrc = [["center", "Tâm"], ["max", "Cao nhất"], ["min", "Thấp nhất"], ["mean", "Trung bình"],
    ["roi_mean", "ROI trung bình"], ["roi_max", "ROI cao nhất"], ...Array.from({ length: nProbes }, (_, i) => [`probe${i + 1}`, `Điểm đo P${i + 1}`])];
  const alarm = [
    F("toggle", "thermal", "alarm_enabled", "Bật cảnh báo nhiệt độ"),
    F("select", "thermal", "alarm_source", "Nguồn đo", { options: alarmSrc }),
    F("number", "thermal", "alarm_high", "Quá cao ≥ (°C, trống = tắt)", { step: 0.5, cast: numOrNull }),
    F("number", "thermal", "alarm_low", "Quá thấp ≤ (°C, trống = tắt)", { step: 0.5, cast: numOrNull }),
    F("number", "thermal", "alarm_hyst", "Độ trễ (°C)", { min: 0, step: 0.1 }),
    F("toggle", "thermal", "alarm_email", "Gửi email"),
    F("toggle", "thermal", "alarm_sound", "Phát âm thanh trên trình duyệt"),
  ];
  const cam = [
    F("toggle", "thermal", "auto_shutter", "Tự hiệu chuẩn khi cảm biến trôi nhiệt (FPA)"),
    F("select", "thermal", "cal_interval", "Hiệu chuẩn định kỳ khi đã ấm máy", { options: CAL_OPTS, cast: Number }),
    F("toggle", "thermal", "enabled", "Bật camera"),
  ];
  const camx = `<dl class="kv2" id="th-camkv"></dl>
    <div class="cfg-foot" style="margin-top:8px"><button class="sm" onclick="thermal('shutter')">Hiệu chuẩn màn trập</button>
    <button class="sm" onclick="thermal('nuc')">NUC đầy đủ</button></div>`;
  box.innerHTML =
    cgroup("meas", "Đo nhiệt độ", meas, "", "Hệ số phát xạ và nhiệt độ phản xạ được đưa vào thuật toán hiệu chuẩn của hãng. Vỏ trái cây và lá cây ≈ 0.95–0.96.") +
    cgroup("noise", "Giảm nhiễu", noise, ffx, "Lọc sọc + trung bình 4 khung giảm nhiễu sọc ~0.09 → ~0.02 °C. File raw Y16 luôn được lưu nguyên gốc.") +
    cgroup("image", "Hình ảnh", image, imgx) +
    cgroup("overlay", "Lớp phủ, điểm đo & vùng ROI", ov, ovx,
      "Trên ảnh nhiệt: <b>nhấp</b> để đặt điểm đo (tối đa 10), <b>kéo</b> để chọn vùng ROI, <b>chuột phải</b> để xoá. Giá trị điểm đo / ROI được ghi vào manifest mỗi lần chụp.") +
    cgroup("iso", "Đường đẳng nhiệt", iso, "", "Chỉ tô trên ảnh xem trực tiếp, không ảnh hưởng dữ liệu lưu.") +
    cgroup("alarm", "Cảnh báo nhiệt độ", alarm, "", "Khi vượt ngưỡng: ghi sự kiện vào các phiên đang chạy, gửi email (nếu bật) và báo trên giao diện.") +
    cgroup("cam", "Camera & hiệu chuẩn", cam, camx,
      "Mỗi lần hiệu chuẩn, camera đóng màn trập và ảnh đứng ~1–3 giây. Giãn chu kỳ thì ít bị đứng hơn nhưng sai số có thể tăng nhẹ giữa hai lần.") +
    foot("thermal");
  $$("details.grp", box).forEach((d) => d.addEventListener("toggle", () => localStorage.setItem("grp-" + d.dataset.grp, d.open ? "1" : "0")));
  bindFields(box, [...meas, ...noise, ...image, ...ov, ...iso, ...alarm, ...cam], (f, v) => {
    if (f.key === "_preset") {
      if (!v) return;
      const e = Number(String(v).split("|")[0]);
      patchSetting("thermal", "emissivity", e);
      const r = $("#f-thermal-emissivity"); r.value = e; r.parentElement.querySelector("output").textContent = e.toFixed(2);
      return;
    }
    patchSetting(f.sec, f.key, v);
    if (f.key === "emissivity") $("#f-thermal-_preset").value = (EMISS_PRESETS.find(([k]) => k && Number(k.split("|")[0]) === v) || [""])[0];
    if (["color_mode", "ambient_mode"].includes(f.key)) setTimeout(renderThermalCfg, 50);
  });
  renderThermalLive();
}
// parts of the open thermal panel that change every second
function renderThermalLive() {
  if ($("#cfg-thermal").hidden || !ST) return;
  const m = ST.thermal || {}, d = ST.devices.thermal, c = d.calibration || {}, info = d.info || {};
  const kv = $("#th-camkv");
  if (kv) {
    const row = (k, v) => `<dt>${k}</dt><dd>${v}</dd>`;
    kv.innerHTML = row("Cảm biến FPA", m.fpa_c != null ? `${m.fpa_c} °C` : "—") + row("Màn trập", m.shutter_c != null ? `${m.shutter_c} °C` : "—") +
      row("Thấu kính", m.lens_c != null ? `${m.lens_c} °C` : "—") + row("Dải đo", m.range === "high" ? "Cao (120–400 °C)" : m.range ? "Thấp (−20–150 °C)" : "—") +
      row("Hiệu chuẩn tiếp", calText(c)) + row("Đã hiệu chuẩn", `${c.count || 0} lần${c.last_dur_s ? ` · lần cuối ${c.last_dur_s}s` : ""}`) +
      row("Mẫu máy", esc(info.model || "—")) + row("Số serial", esc(info.serial || "—")) +
      row("Firmware", esc(info.sw_version ? `hw ${info.hw_version} · sw ${info.sw_version}` : "—"));
  }
  const pb = $("#th-probes");
  if (pb) {
    const pr = S.thermal.probes || [], vals = m.probes_c || [];
    const roi = S.thermal.roi ? (m.roi ? `<span class="pchip roi">ROI ${m.roi.mean_c.toFixed(2)} °C <small>(${m.roi.min_c.toFixed(1)}–${m.roi.max_c.toFixed(1)}, σ ${m.roi.std_c})</small>
      <button class="x" onclick="clearRoi()">✕</button></span>` : `<span class="pchip roi">ROI</span>`) : "";
    pb.innerHTML = roi + pr.map((p, i) => `<span class="pchip">P${i + 1} <b>${vals[i] != null ? vals[i].toFixed(1) : "--"}</b> °C<button class="x" onclick="removeProbe(${i})">✕</button></span>`).join("") ||
      `<span class="muted">Chưa có điểm đo / vùng ROI.</span>`;
  }
}
function calText(c) {
  if (!c) return "—";
  if (c.calibrating) return `<b class="warn">đang hiệu chuẩn (${c.kind})...</b>`;
  if (!S.thermal.auto_shutter) return "tự động đang tắt";
  const parts = [];
  if (c.next_s != null) parts.push(`định kỳ sau ${Math.round(c.next_s)}s`);
  else if (S.thermal.cal_interval && !c.warm) parts.push("đang khởi động (≤ 6 phút đầu)");
  parts.push(`trôi nhiệt ${Math.round(c.drift_pct || 0)}%`);
  return parts.join(" · ");
}
async function flatfield() {
  if (!confirm("Hướng camera nhiệt vào một bề mặt có nhiệt độ đồng đều (tường, tấm bìa, nắp che) rồi bấm OK.\nCamera sẽ chụp ~4 giây để tạo bản đồ nhiễu cố định.")) return;
  await thermal("flatfield");
  setTimeout(() => { if (!$("#cfg-thermal").hidden) renderThermalCfg(); }, 6000);
}
function colorFromFrame() {
  if (!ST || !ST.thermal) return;
  patchSetting("thermal", "color_mode", "fixed");
  patchSetting("thermal", "color_min", Math.floor(ST.thermal.color_min_c * 2) / 2);
  patchSetting("thermal", "color_max", Math.ceil(ST.thermal.color_max_c * 2) / 2);
  setTimeout(renderThermalCfg, 50);
}
function thermalImageDefaults() {
  Object.entries(IMAGE_DEFAULTS).forEach(([k, v]) => patchSetting("thermal", k, v));
  setTimeout(renderThermalCfg, 50);
}
function removeProbe(i) { const p = [...(S.thermal.probes || [])]; p.splice(i, 1); patchSetting("thermal", "probes", p); renderThermalLive(); }
function clearProbes() { patchSetting("thermal", "probes", []); renderThermalLive(); }
function clearRoi() { patchSetting("thermal", "roi", null); renderThermalLive(); }

// ---------------------------------------- thermal view: probes, ROI, cursor temperature
const thBox = $(".view.thermal"), thImg = $("#img-thermal");
function thRect() {
  const r = thImg.getBoundingClientRect(), nw = thImg.naturalWidth, nh = thImg.naturalHeight;
  if (!nw || !nh) return null;
  const k = Math.min(r.width / nw, r.height / nh), w = nw * k, h = nh * k;
  return { x: r.left + (r.width - w) / 2, y: r.top + (r.height - h) / 2, w, h };
}
function thPoint(e, clamp = false) {
  const R = thRect(); if (!R) return null;
  let x = (e.clientX - R.x) / R.w, y = (e.clientY - R.y) / R.h;
  if (clamp) { x = Math.min(1, Math.max(0, x)); y = Math.min(1, Math.max(0, y)); }
  else if (x < 0 || x > 1 || y < 0 || y > 1) return null;
  return [x, y];
}
let thDrag = null, tmap = null, tmapAt = 0, tmapBusy = false;
async function thTemps() {
  if (tmapBusy || (tmap && Date.now() - tmapAt < 400)) return tmap;
  tmapBusy = true;
  try {
    const r = await fetch("/api/thermal/temps", { cache: "no-store" });
    if (r.ok) { tmap = { w: +r.headers.get("X-Width"), h: +r.headers.get("X-Height"), k: +r.headers.get("X-Scale") || 50, d: new Int16Array(await r.arrayBuffer()) }; tmapAt = Date.now(); }
  } catch { /* keep last */ } finally { tmapBusy = false; }
  return tmap;
}
function draft(a, b) {
  let el = $("#roi-draft");
  if (!a) { if (el) el.remove(); return; }
  if (!el) { el = document.createElement("div"); el.id = "roi-draft"; thBox.appendChild(el); }
  const R = thRect(), B = thBox.getBoundingClientRect();
  const x0 = Math.min(a[0], b[0]), y0 = Math.min(a[1], b[1]), x1 = Math.max(a[0], b[0]), y1 = Math.max(a[1], b[1]);
  Object.assign(el.style, { left: `${R.x - B.left + x0 * R.w}px`, top: `${R.y - B.top + y0 * R.h}px`, width: `${(x1 - x0) * R.w}px`, height: `${(y1 - y0) * R.h}px` });
}
thBox.addEventListener("mousedown", (e) => {
  if (e.button !== 0 || e.target.closest("button,a")) return;
  const p = thPoint(e); if (!p) return;
  e.preventDefault(); thDrag = { a: p, b: p };
});
window.addEventListener("mousemove", (e) => {
  if (thDrag) { thDrag.b = thPoint(e, true); draft(thDrag.a, thDrag.b); }
});
window.addEventListener("mouseup", (e) => {
  if (!thDrag) return;
  const { a } = thDrag, b = thPoint(e, true) || thDrag.b; thDrag = null; draft(null);
  if (!S) return;
  if (Math.hypot(b[0] - a[0], b[1] - a[1]) < 0.025) {
    const p = [...(S.thermal.probes || [])];
    if (p.length >= 10) { toast("Tối đa 10 điểm đo", true); return; }
    p.push([+a[0].toFixed(4), +a[1].toFixed(4)]);
    patchSetting("thermal", "probes", p); toast(`Đã đặt điểm đo P${p.length}`);
  } else {
    patchSetting("thermal", "roi", [Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.max(a[0], b[0]), Math.max(a[1], b[1])].map((v) => +v.toFixed(4)));
    toast("Đã chọn vùng ROI");
  }
  renderThermalLive();
});
thBox.addEventListener("contextmenu", (e) => {
  const p = thPoint(e); if (!p || !S) return;
  e.preventDefault();
  const pr = S.thermal.probes || [];
  let best = -1, bd = 0.06;
  pr.forEach((q, i) => { const d = Math.hypot(q[0] - p[0], q[1] - p[1]); if (d < bd) { bd = d; best = i; } });
  if (best >= 0) removeProbe(best);
  else if (S.thermal.roi) clearRoi();
});
thBox.addEventListener("mousemove", async (e) => {
  const p = thPoint(e), tip = $("#tip");
  if (!p || thDrag) { if (!thDrag) tip.hidden = true; return; }
  const m = await thTemps();
  if (!m || !thPoint(e)) return;
  const x = Math.min(m.w - 1, Math.floor(p[0] * m.w)), y = Math.min(m.h - 1, Math.floor(p[1] * m.h));
  tip.textContent = `${(m.d[y * m.w + x] / m.k).toFixed(2)} °C\n(${x}, ${y})`;
  tip.hidden = false;
  tip.style.left = `${Math.min(e.clientX + 14, innerWidth - 120)}px`; tip.style.top = `${e.clientY + 14}px`;
});
thBox.addEventListener("mouseleave", () => { if (!thDrag) $("#tip").hidden = true; });

// -------------------------------------------------- thermal history chart + alarm
let thMinutes = 15, thHist = [], thFetched = 0;
$$("#th-range button").forEach((b) => b.addEventListener("click", () => {
  $$("#th-range button").forEach((x) => x.classList.toggle("on", x === b));
  thMinutes = Number(b.dataset.m); thFetched = 0;
}));
async function updateThermalChart() {
  if (Date.now() - thFetched < 5000) return;
  thFetched = Date.now();
  try { thHist = await api(`/api/thermal/history?minutes=${thMinutes}`); } catch { return; }
  drawThermalChart();
}
function drawThermalChart() {
  const cv = $("#th-chart"); if (!cv) return;
  const [g, W, H] = setupCanvas(cv);
  if (thHist.length < 2) { g.fillStyle = "#8a949d"; g.font = "12px system-ui"; g.fillText("Đang thu thập lịch sử nhiệt độ...", 8, H / 2); return; }
  const series = [[1, "#f2f2f2", "Tâm"], [2, "#ff6b5b", "Max"], [3, "#5aa4e6", "Min"], [5, "#74c476", "ROI"]];
  const vals = thHist.flatMap((r) => series.map(([i]) => r[i])).filter((v) => v != null);
  let lo = Math.min(...vals), hi = Math.max(...vals);
  if (hi - lo < 1) { const mid = (hi + lo) / 2; lo = mid - 0.5; hi = mid + 0.5; }
  const t0 = thHist[0][0], t1 = thHist[thHist.length - 1][0], x0 = 36, x1 = W - 6, y0 = 6, y1 = H - 18;
  for (const [i, col] of series) {
    g.strokeStyle = col; g.lineWidth = 1.4; g.beginPath(); let first = true, prev = null;
    for (const r of thHist) {
      const v = r[i];
      if (v == null || (prev && r[0] - prev > Math.max(20, (t1 - t0) / 50))) first = true;
      prev = r[0]; if (v == null) continue;
      const x = x0 + (r[0] - t0) / Math.max(1, t1 - t0) * (x1 - x0), y = y1 - (v - lo) / (hi - lo) * (y1 - y0);
      first ? g.moveTo(x, y) : g.lineTo(x, y); first = false;
    }
    g.stroke();
  }
  const a = S && S.thermal.alarm_enabled ? [S.thermal.alarm_high, S.thermal.alarm_low] : [];
  g.setLineDash([4, 4]); g.strokeStyle = "#e5604f";
  for (const v of a) if (v != null && v >= lo && v <= hi) { const y = y1 - (v - lo) / (hi - lo) * (y1 - y0); g.beginPath(); g.moveTo(x0, y); g.lineTo(x1, y); g.stroke(); }
  g.setLineDash([]);
  g.font = "11px ui-monospace, Consolas, monospace"; g.fillStyle = "#8a949d";
  g.fillText(hi.toFixed(1), 0, 14); g.fillText(lo.toFixed(1), 0, y1);
  g.fillText(fmtClock(t0).slice(0, 5), x0, H - 3); g.textAlign = "right"; g.fillText(fmtClock(t1).slice(0, 5), x1, H - 3);
  let lx = x1 - 70;
  for (const [i, col, name] of series.slice().reverse()) {
    if (!thHist.some((r) => r[i] != null)) continue;
    g.fillStyle = col; g.fillText(name, lx + 40, 14); lx -= 42;
  }
  g.textAlign = "left";
}
let audioCtx = null, lastBeep = 0;
document.addEventListener("pointerdown", () => { if (!audioCtx) try { audioCtx = new AudioContext(); } catch { /* no audio */ } }, { once: true });
function beep() {
  if (!audioCtx || Date.now() - lastBeep < 2000) return;
  lastBeep = Date.now();
  const o = audioCtx.createOscillator(), gn = audioCtx.createGain();
  o.frequency.value = 880; gn.gain.value = 0.08; o.connect(gn); gn.connect(audioCtx.destination);
  o.start(); o.stop(audioCtx.currentTime + 0.25);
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
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if ($(".drawer.on")) closeDrawer(); else closeCfg();
});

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
    thermal_save: { temp_npy: f.th_temp.checked, raw_npy: f.th_raw.checked, color_png: f.th_color.checked,
      tiff: f.th_tiff.checked, csv: f.th_csv.checked, color_scale: num("th_scale"), color_smooth: f.th_smooth.checked,
      color_overlay: f.th_overlay.checked },
    thermal_cal_policy: f.thermal_cal_policy.value, thermal_cal_wait_s: num("thermal_cal_wait_s"),
    thermal_shutter_before: f.thermal_shutter_before.checked,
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
  ];
  // which kinds of mail are sent; stored in settings.notify.events
  const ev = S.notify.events || {};
  const events = [
    ["device", "Thiết bị mất kết nối / kết nối lại", "Camera RGB, camera nhiệt hoặc TH10S mất kết nối quá thời gian chờ, kết nối lại, hoặc driver bị treo phải khởi động lại dịch vụ."],
    ["session", "Phiên bắt đầu / hoàn tất / dừng", "Email khi một phiên ghi bắt đầu (kể cả hẹn giờ), hoàn tất điều kiện dừng hoặc bị dừng tay."],
    ["session_problem", "Sự cố phiên ghi", "Phiên bị lỗi, tạm dừng do hết dung lượng, thiếu một nguồn dữ liệu 3 lần liên tiếp, hoặc tự khôi phục sau khi server khởi động lại."],
    ["thermal_alarm", "Cảnh báo nhiệt độ (camera nhiệt)", "Vượt ngưỡng cảnh báo cấu hình trong camera nhiệt (cần bật thêm 'Gửi email' trong phần cảnh báo của camera nhiệt)."],
    ["disk", "Ổ đĩa server sắp đầy", "Dung lượng trống thấp hơn ngưỡng cảnh báo trong phần Lưu trữ."],
    ["service", "Dịch vụ khởi động", "Dịch vụ vừa chạy lên: sau khi server bật lại, cập nhật, hoặc tự phục hồi sau sự cố."],
    ["drive", "Lỗi tải lên Google Drive", "Tải lên Drive lỗi liên tục khi có mạng, quyền Google hết hạn, hoặc Drive sắp đầy. Mặc định tắt: mất mạng ban đêm và giới hạn tốc độ của Google là bình thường, dữ liệu sẽ tự tải bù."],
  ].map(([k, label, tip]) => F("toggle", "notify_events", k, label, { value: ev[k] !== false, tip }));
  const other = [
    F("number", "storage", "min_free_gb", "Tạm dừng phiên khi trống < (GB)", { step: 0.5 }),
    F("number", "storage", "warn_free_gb", "Cảnh báo khi trống < (GB)", { step: 1 }),
    F("number", "watchdog", "stale_s", "Không có dữ liệu sau (s) → kết nối lại", { min: 3 }),
    F("number", "watchdog", "exit_on_hang_s", "Thread treo sau (s) → khởi động lại dịch vụ", { min: 30 }),
    F("number", "ui", "preview_fps", "FPS xem trực tiếp", { min: 1, max: 30 }),
  ];
  const sync = [
    F("toggle", "sync", "enabled", "Tự động tải lên Google Drive"),
    F("number", "sync", "interval_min", "Chu kỳ tải lên khi có mạng (phút)", { min: 1, max: 1440 }),
    F("text", "sync", "bwlimit", "Giới hạn băng thông", { ph: "trống = không giới hạn, vd 2M" }),
    F("number", "sync", "transfers", "Số file tải song song", { min: 1, max: 16 }),
    F("number", "sync", "min_age_s", "Video: chờ ghi xong (giây không đổi)", { min: 5 }),
    F("number", "sync", "live_every_min", "File CSV/log đang ghi: tải lại mỗi (phút)", { min: 5, max: 1440,
      tip: "manifest.csv, timestamp.csv, env.csv, events.log của phiên đang chạy lớn dần liên tục; chỉ tải bản mới nhất lên Drive tối đa mỗi N phút để tiết kiệm băng thông. Khi phiên dừng, bản cuối cùng được tải ngay." }),
  ];
  const box = $("#system-form");
  box.innerHTML = group("Email (Gmail app password)", notify,
    `<div class="cfg-foot" style="margin-top:10px"><button class="sm" onclick="testMail()">Gửi email thử</button><span id="mail-msg" class="msg"></span></div>`,
    S.notify.password_set ? "App password đã cấu hình trong .env trên server." : "⚠ Chưa có SMTP_PASSWORD trong .env trên server.") +
    group("Loại email thông báo", events, "", "Bật / tắt từng loại email. Các sự kiện vẫn được ghi trong lịch sử thông báo bên dưới và events.log của phiên.") +
    group("Đồng bộ Google Drive", sync, `<div id="sync-status" class="sync-box"></div>
      <div class="cfg-foot"><button class="sm" onclick="syncRun()">Đồng bộ ngay</button>
        <button class="sm primary" onclick="syncVerify()" data-tip="Liệt kê toàn bộ file trên Google Drive và so với file trên server: bao nhiêu / bao nhiêu file đã có trên Drive, theo từng phiên. File thiếu sẽ được tự động tải bù.">Kiểm tra đồng bộ với Drive</button>
        <button class="sm ghost" onclick="syncRun(true)" data-tip="Quên danh sách file đã tải và so sánh lại từng file với Drive (dùng khi đã xoá/sửa file trên Drive). Không tải lại file đã giống nhau.">So sánh lại toàn bộ</button></div>
      <div id="sync-verify" class="sync-verify"></div>
      <details class="sync-auth"><summary>Kết nối / đổi tài khoản Google</summary>
        <ol><li>Trên máy tính có trình duyệt, cài <a href="https://rclone.org/downloads/" target="_blank" rel="noopener">rclone</a> và chạy: <code>rclone authorize "drive"</code>
            – nên dùng OAuth client riêng: <code>rclone authorize "drive" "CLIENT_ID" "CLIENT_SECRET"</code> và điền client_id / client_secret bên dưới
            (client dùng chung của rclone hay bị Google giới hạn tốc độ).</li>
          <li>Đăng nhập tài khoản Google sẽ chứa dữ liệu, bấm Cho phép.</li>
          <li>Dán toàn bộ đoạn rclone in ra (từ <code>{</code> đến <code>}</code>) vào ô dưới.</li></ol>
        <textarea id="sync-token" rows="3" placeholder='{"access_token":"...","refresh_token":"...","expiry":"..."}'></textarea>
        <div class="row2"><input id="sync-cid" placeholder="client_id (tuỳ chọn)"><input id="sync-csec" placeholder="client_secret (tuỳ chọn)"></div>
        <div class="cfg-foot"><button class="sm primary" onclick="syncToken()">Lưu & kiểm tra</button><span id="sync-msg" class="msg"></span></div>
      </details>`,
    "Tự tải toàn bộ dữ liệu lên Drive khi có mạng; mất mạng (ban đêm) vẫn ghi bình thường, có mạng lại sẽ tự tải bù. Chỉ thêm/cập nhật, không bao giờ xoá trên Drive.") +
    group("Lưu trữ, watchdog, giao diện", other) + `<div class="cfg-foot"><span class="saved-flag saved"></span></div>`;
  renderSyncStatus(ST && ST.sync);
  try { renderSyncStatus(await api("/api/sync")); } catch { /* optional */ }
  bindFields(box, [...notify, ...events, ...sync, ...other], (f, v) => {
    if (f.sec === "notify_events") {
      S.notify.events = { ...(S.notify.events || {}), [f.key]: v };
      return patchSetting("notify", "events", { ...S.notify.events });
    }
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
      <a class="btn sm ghost" href="/api/sessions/${enc}/file/timestamp.csv" target="_blank" data-tip="Thời gian thống nhất + đường dẫn dữ liệu RGB / nhiệt / môi trường của từng lần chụp">timestamp.csv</a>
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

// ================================================================ hover help
// One short explanation per adjustable parameter, shown when hovering the control.
const TIPS = {
  // RGB stream
  "rgb.enabled": "Bật/tắt camera RGB. Khi tắt, các phiên ghi bỏ qua nguồn RGB.",
  "rgb._res": "Kích thước ảnh camera trả về. Lớn hơn = chi tiết hơn nhưng file nặng hơn. Đổi sẽ mở lại camera (~3 giây).",
  "rgb.fps": "Số khung hình/giây camera gửi về. Chỉ ảnh hưởng tốc độ xem trực tiếp và chế độ ghi liên tục.",
  "rgb.fourcc": "Định dạng truyền từ camera: MJPG (nén, hỗ trợ độ phân giải cao) hoặc YUYV (không nén, chỉ độ phân giải thấp).",
  "rgb.rotate": "Xoay ảnh trước khi hiển thị và lưu, dùng khi camera gắn nghiêng/ngược.",
  "rgb.flip": "Lật gương ngang ảnh trước khi hiển thị và lưu.",
  // V4L2 controls (names reported by the webcam driver)
  "v4l2.brightness": "Độ sáng chung của ảnh (cộng thêm mức sáng). Không thay đổi lượng sáng thật mà cảm biến nhận.",
  "v4l2.contrast": "Độ chênh lệch giữa vùng sáng và vùng tối.",
  "v4l2.saturation": "Độ đậm của màu. Quá cao làm màu trái cây bị sai lệch.",
  "v4l2.hue": "Dịch tông màu.",
  "v4l2.gamma": "Đường cong sáng tối: tăng làm vùng tối sáng lên mà không cháy vùng sáng.",
  "v4l2.gain": "Khuếch đại tín hiệu cảm biến: ảnh sáng hơn khi thiếu sáng nhưng nhiều hạt nhiễu hơn.",
  "v4l2.power_line_frequency": "Chống nhấp nháy do đèn điện. Việt Nam dùng điện 50 Hz.",
  "v4l2.white_balance_temperature": "Nhiệt độ màu (K) của cân bằng trắng. Cố định giá trị này để màu không tự đổi theo ánh sáng trong ngày.",
  "v4l2.white_balance_automatic": "Tự cân bằng trắng. Nên tắt khi thu dữ liệu theo thời gian để màu nhất quán.",
  "v4l2.sharpness": "Mức làm nét do camera xử lý. Cao quá sẽ tạo viền giả quanh vật.",
  "v4l2.backlight_compensation": "Bù sáng khi vật thể ngược sáng.",
  "v4l2.auto_exposure": "Chế độ phơi sáng. Manual = giữ cố định (khuyến nghị cho dữ liệu theo thời gian), Aperture Priority = camera tự chỉnh.",
  "v4l2.exposure_time_absolute": "Thời gian phơi sáng (đơn vị 100 µs). Chỉ có tác dụng khi phơi sáng ở chế độ Manual.",
  "v4l2.exposure_dynamic_framerate": "Cho phép camera giảm FPS khi thiếu sáng để phơi sáng lâu hơn.",
  "v4l2.focus_automatic_continuous": "Tự lấy nét liên tục.",
  "v4l2.focus_absolute": "Vị trí lấy nét cố định.",
  // thermal: measurement
  "thermal._preset": "Chọn vật liệu để điền nhanh hệ số phát xạ. Trái cây, rau, lá có ε ≈ 0.95–0.96.",
  "thermal.emissivity": "Hệ số phát xạ ε: khả năng vật thể phát bức xạ nhiệt (0.10–1.00). Sai ε sẽ làm nhiệt độ đo bị lệch; vật càng bóng thì ε càng thấp.",
  "thermal.ambient_mode": "Nhiệt độ phản xạ (môi trường) dùng để bù phần bức xạ xung quanh bị vật phản lại. 'Từ TH10S' lấy số đo thật của cảm biến môi trường.",
  "thermal.ambient_temp": "Nhiệt độ môi trường dùng khi chọn 'Nhập tay'.",
  // thermal: noise
  "thermal.destripe": "Loại bỏ các sọc ngang/dọc đặc trưng của cảm biến vi nhiệt kế (lệch offset theo hàng/cột). Không làm thay đổi mức nhiệt độ trung bình.",
  "thermal.destripe_strength": "Mức trừ sọc: 1.0 = trừ toàn bộ phần lệch ước lượng. Giảm xuống nếu thấy chi tiết thật dạng đường thẳng bị mờ.",
  "thermal.avg_frames": "Lấy trung bình N khung gần nhất: nhiễu hạt giảm theo √N nhưng ảnh phản ứng chậm hơn với vật chuyển động. Bộ đệm được xoá sau mỗi lần hiệu chuẩn.",
  "thermal.tff_std": "Bộ lọc nhiễu thời gian của hãng: điểm ảnh đứng yên được làm mịn, vùng thay đổi nhanh được giữ nguyên. Giá trị càng cao lọc càng mạnh.",
  "thermal.spatial_sigma": "Làm mờ Gauss nhẹ trên ảnh nhiệt độ. Giảm nhiễu hạt nhưng mất chi tiết nhỏ; thường để tắt.",
  "thermal.flatfield": "Trừ bản đồ nhiễu cố định đã chụp trên bề mặt đồng nhiệt (nút 'Chụp flat-field').",
  // thermal: image
  "thermal.palette": "Bảng màu giả để hiển thị và lưu ảnh màu. Không ảnh hưởng dữ liệu nhiệt độ (.npy/.tif).",
  "thermal.brightness": "Độ sáng của ảnh màu (công thức gốc của camera, mỗi bước +5 mức xám). Chỉ ảnh hưởng ảnh màu.",
  "thermal.contrast": "Độ tương phản của ảnh màu: 128 = giữ nguyên, lớn hơn = tách màu mạnh hơn. Chỉ ảnh hưởng ảnh màu.",
  "thermal.color_mode": "Tự động: dải màu co giãn theo từng khung (1–99%). Cố định: cùng một màu luôn ứng với cùng một nhiệt độ, nên so sánh ảnh theo thời gian được.",
  "thermal.color_min": "Nhiệt độ ứng với màu thấp nhất của bảng màu (chế độ Cố định).",
  "thermal.color_max": "Nhiệt độ ứng với màu cao nhất của bảng màu (chế độ Cố định).",
  "thermal.rotate": "Xoay ảnh nhiệt (ảnh hiển thị, ảnh lưu và ma trận nhiệt độ) theo hướng gắn camera.",
  "thermal.flip": "Lật gương ngang ảnh nhiệt và ma trận nhiệt độ.",
  "thermal.smooth_view": "Nội suy bicubic khi phóng to ảnh xem trực tiếp. Tắt để thấy đúng từng pixel 120×90 của cảm biến.",
  // thermal: overlays / isotherm / alarm
  "thermal.ov_center": "Vẽ vòng tròn tại tâm ảnh (giá trị 'Tâm').",
  "thermal.ov_extremes": "Đánh dấu điểm nóng nhất (+ trắng) và lạnh nhất (+ xanh). Chỉ trên ảnh xem trực tiếp.",
  "thermal.iso_enabled": "Tô màu các vùng có nhiệt độ trên/dưới ngưỡng để thấy nhanh vùng bất thường. Chỉ trên ảnh xem trực tiếp.",
  "thermal.iso_mode": "Tô các điểm có nhiệt độ cao hơn hay thấp hơn ngưỡng.",
  "thermal.iso_threshold": "Nhiệt độ ngưỡng của đường đẳng nhiệt.",
  "thermal.iso_color": "Màu dùng để tô vùng vượt ngưỡng.",
  "thermal.alarm_enabled": "Bật theo dõi ngưỡng nhiệt độ: ghi sự kiện, gửi email, báo trên giao diện.",
  "thermal.alarm_source": "Giá trị được so với ngưỡng: tâm, max/min/trung bình toàn ảnh, vùng ROI hoặc một điểm đo.",
  "thermal.alarm_high": "Báo động khi giá trị ≥ ngưỡng này. Để trống để tắt.",
  "thermal.alarm_low": "Báo động khi giá trị ≤ ngưỡng này. Để trống để tắt.",
  "thermal.alarm_hyst": "Vùng trễ: chỉ hết báo động khi giá trị quay về cách ngưỡng ít nhất bấy nhiêu độ. Tránh báo liên tục khi dao động quanh ngưỡng.",
  "thermal.alarm_email": "Gửi email khi bắt đầu báo động (tối đa 1 lần mỗi 'Lặp lại cảnh báo sau' trong Cài đặt).",
  "thermal.alarm_sound": "Phát tiếng bíp trên trình duyệt đang mở trang này khi có báo động.",
  // thermal: camera
  "thermal.auto_shutter": "Tự đóng màn trập để hiệu chỉnh lại offset khi nhiệt độ cảm biến (FPA) trôi (logic giống app gốc của hãng). Tắt sẽ làm nhiệt độ sai dần.",
  "thermal.cal_interval": "Sau 6 phút đầu, camera hiệu chuẩn định kỳ dù không trôi nhiệt. Chu kỳ dài thì ảnh ít bị đứng hơn nhưng sai số có thể tăng nhẹ.",
  "thermal.enabled": "Bật/tắt camera nhiệt.",
  // env
  "env.enabled": "Bật/tắt cảm biến nhiệt độ/độ ẩm TH10S.",
  "env.poll_interval_s": "Bao lâu đọc cảm biến một lần. Cảm biến cập nhật khoảng 1 lần/giây.",
  "env.address": "Địa chỉ Modbus của TH10S (mặc định 1).",
  "env.baud": "Tốc độ truyền RS485, phải trùng với cấu hình cảm biến (mặc định 9600).",
  "env.port": "Cổng serial của bộ chuyển USB-RS485. 'auto' = tự tìm bộ FTDI.",
  // system
  "notify.enabled": "Bật/tắt toàn bộ email thông báo.",
  "notify.smtp_user": "Tài khoản Gmail dùng để gửi. Mật khẩu ứng dụng nằm trong file .env trên server.",
  "notify.recipients": "Các địa chỉ nhận email, cách nhau bởi dấu phẩy.",
  "notify.device_down_grace_s": "Thiết bị phải mất kết nối liên tục bấy nhiêu giây mới gửi email (tránh báo khi rút cắm nhanh).",
  "notify.repeat_after_min": "Cùng một cảnh báo chỉ gửi lại sau khoảng thời gian này.",
  "storage.min_free_gb": "Khi dung lượng trống dưới mức này, các phiên tự tạm dừng để không làm đầy ổ đĩa.",
  "storage.warn_free_gb": "Gửi email cảnh báo khi dung lượng trống dưới mức này.",
  "watchdog.stale_s": "Thiết bị báo trực tuyến nhưng không có dữ liệu mới trong bấy nhiêu giây thì tự kết nối lại.",
  "watchdog.exit_on_hang_s": "Luồng đọc thiết bị bị treo quá lâu thì khởi động lại dịch vụ. Docker tự chạy lại và các phiên được khôi phục.",
  "ui.preview_fps": "Số khung/giây của ảnh xem trực tiếp trên trình duyệt. Không ảnh hưởng dữ liệu ghi.",
};
// session form inputs, by name
const FORM_TIPS = {
  name: "Tên phiên, được đưa vào tên thư mục dữ liệu.",
  label: "Nhãn ghi vào từng dòng manifest (ví dụ: tên giống, mức chín).",
  notes: "Ghi chú tự do, lưu trong session.json và README.txt.",
  src_rgb: "Thu ảnh từ camera RGB.", src_thermal: "Thu dữ liệu từ camera nhiệt.", src_env: "Ghi nhiệt độ/độ ẩm môi trường (env.csv và từng lần chụp).",
  interval_s: "Khoảng cách giữa hai lần chụp (giây).",
  burst_count: "Số ảnh trong mỗi chuỗi chụp liên tiếp.", burst_gap_ms: "Khoảng cách giữa các ảnh trong một chuỗi (ms).",
  fps_rgb: "Số khung RGB/giây khi ghi liên tục.", fps_thermal: "Số khung nhiệt/giây khi ghi liên tục (tối đa ~10).",
  stream_rgb_format: "JPG từng khung (dễ dùng cho AI, nặng) hoặc video MKV chia đoạn (nhẹ).",
  segment_s: "Độ dài mỗi đoạn video / mỗi file dữ liệu nhiệt khi ghi liên tục.",
  stream_thermal_color_video: "Ghi thêm video ảnh màu nhiệt để xem nhanh (dữ liệu °C vẫn lưu riêng trong .npz).",
  start_at: "Hẹn giờ bắt đầu. Để trống = bắt đầu ngay.",
  stop_type: "Điều kiện kết thúc phiên: dừng tay, sau một khoảng thời gian, đủ số lần chụp, hoặc đến một thời điểm.",
  duration_min: "Phiên tự kết thúc sau số phút này.", count: "Phiên tự kết thúc khi đủ số lần chụp này.", until: "Phiên tự kết thúc vào thời điểm này.",
  win_enabled: "Chỉ chụp trong khung giờ hằng ngày (ví dụ 06:00–18:00), ngoài giờ thì chờ.",
  win_start: "Giờ bắt đầu khung chụp hằng ngày.", win_end: "Giờ kết thúc khung chụp hằng ngày.",
  rgb_format: "JPG (nhỏ, nén có mất mát) hoặc PNG (không mất mát, nặng hơn khoảng 5–10 lần).",
  jpg_quality: "Chất lượng nén JPG (50–100).",
  sync_tolerance_ms: "Khung hình của mỗi thiết bị phải nằm trong khoảng lệch này so với thời điểm chụp mới được ghép thành một lần chụp.",
  env_log_interval_s: "Chu kỳ ghi env.csv. 0 = ghi mọi lần đọc cảm biến.",
  retries: "Số lần thử lại khi một thiết bị chưa trả dữ liệu trong một lần chụp.",
  th_temp: "Ma trận nhiệt độ °C (float32, đã lọc nhiễu). Dạng tốt nhất để huấn luyện AI.",
  th_raw: "Giá trị thô Y16 của cảm biến, chưa lọc và chưa đổi sang °C. Dùng để tự xử lý lại sau này.",
  th_color: "Ảnh màu giả dạng PNG để xem nhanh.",
  th_tiff: "TIFF float32: mỗi pixel là °C, kèm metadata (ε, nhiệt độ phản xạ, FPA, thời gian). Mở được bằng ImageJ, QGIS, MATLAB.",
  th_csv: "Ma trận nhiệt độ dạng CSV, mở được bằng Excel.",
  th_scale: "Phóng to ảnh màu PNG khi lưu (ảnh gốc của cảm biến là 120×90).",
  th_smooth: "Nội suy bicubic khi phóng to ảnh màu. Tắt để giữ đúng từng pixel.",
  th_overlay: "Ghi thời gian, nhiệt độ tâm/max/min và thang màu lên ảnh PNG. Không nên bật nếu dùng ảnh để huấn luyện AI.",
  thermal_cal_policy: "Khi lần chụp trúng lúc camera nhiệt đang hiệu chuẩn (ảnh đứng): chờ khung mới ổn định, bỏ qua nguồn nhiệt, hoặc dùng khung cuối (có gắn cờ).",
  thermal_cal_wait_s: "Thời gian chờ tối đa cho một lần hiệu chuẩn.",
  thermal_shutter_before: "Hiệu chuẩn màn trập ngay trước mỗi lần chụp để nhiệt độ chính xác nhất. Mỗi lần chụp chậm thêm ~2 giây, nên dùng với chu kỳ ≥ 30 giây.",
  require_all: "Thiếu bất kỳ nguồn nào thì bỏ cả lần chụp (sau khi đã thử lại).",
};
const ptip = document.createElement("div");
ptip.className = "ptip"; ptip.hidden = true; document.body.appendChild(ptip);
function tipFor(el) {
  if (el.dataset.tip) return el.dataset.tip;
  const k = el.querySelector("[data-key]");
  if (k) return TIPS[`${k.dataset.sec}.${k.dataset.key}`] || "";
  return "";
}
document.addEventListener("mouseover", (e) => {
  const el = e.target.closest("[data-tip], .f");
  const text = el ? tipFor(el) : "";
  if (!text) { ptip.hidden = true; return; }
  ptip.textContent = text; ptip.hidden = false;
  const r = el.getBoundingClientRect(), w = Math.min(320, innerWidth - 16);
  ptip.style.maxWidth = `${w}px`;
  const left = Math.max(8, Math.min(r.left, innerWidth - w - 8));
  const below = r.bottom + 6 + ptip.offsetHeight < innerHeight;
  ptip.style.left = `${left}px`;
  ptip.style.top = `${below ? r.bottom + 6 : r.top - ptip.offsetHeight - 6}px`;
});
document.addEventListener("scroll", () => (ptip.hidden = true), true);
function applyFormTips() {
  const form = $("#new-form");
  for (const [name, text] of Object.entries(FORM_TIPS)) {
    const inp = form.elements[name];
    const el = inp && (inp.length && !inp.tagName ? inp[0] : inp);
    const host = el && (el.closest("label") || el.parentElement);
    if (host) host.dataset.tip = text;
  }
}

// =================================================================== boot
(async function boot() {
  try { S = await api("/api/settings"); } catch { S = null; }
  applyFormTips();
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
  window.addEventListener("resize", () => { drawEnv(); drawTimeline(); drawThermalChart(); });
  const m = location.hash.match(/cfg-(rgb|thermal|env)/);   // deep link: #cfg-thermal opens that panel
  if (m) setTimeout(() => openCfg(m[1]), 500);
  if (location.hash === "#system") setTimeout(() => openDrawer("system"), 300);   // e.g. link in the sync mail
})();
