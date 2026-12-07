"""FastAPI web server: UI, REST API, live MJPEG previews, dataset download."""
from __future__ import annotations

import asyncio
import base64
import logging
import logging.handlers
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

import numpy as np
from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import config
from .devices.env import list_serial_ports
from .devices.manager import DeviceManager
from .devices.rgb import list_video_devices
from .notifier import notifier
from . import dataset
from .recorder import Recorder, SessionError
from .sync import sync
from .timefmt import file_stamp
from .util import dir_size_bytes, disk_free_gb, mkdirs, now_iso, own_tree, parse_iso

# ------------------------------------------------------------------ logging
mkdirs(config.LOG_DIR)
own_tree(config.LOG_DIR)
_fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
_fh = logging.handlers.RotatingFileHandler(config.LOG_DIR / "app.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
_fh.setFormatter(_fmt)
_sh = logging.StreamHandler()
_sh.setFormatter(_fmt)
logging.basicConfig(level=logging.INFO, handlers=[_fh, _sh])
logging.getLogger("usb").setLevel(logging.WARNING)
log = logging.getLogger("app")

STATIC = Path(__file__).resolve().parent / "static"
devices = DeviceManager()
recorder = Recorder(devices)
# thermal alarms (and similar device events) also go to the events.log of running sessions
devices.event_sinks.append(lambda msg, level: [s.event(msg, level) for s in recorder.active()])


@asynccontextmanager
async def lifespan(_app: FastAPI):
    log.info("starting (simulate=%s, data=%s)", config.SIMULATE, config.DATA_DIR)
    mkdirs(config.CACHE_DIR / "uti120")
    own_tree(config.CACHE_DIR)
    own_tree(config.LOG_DIR)
    devices.start()
    recorder.load_existing()
    sync.start()
    notifier.notify("Service started",
                    f"The dataset collection service started at {now_iso()}.\n"
                    "If you did not restart it yourself, it recovered from a crash or a server reboot; "
                    "interrupted sessions were resumed automatically.",
                    key="service-start", level="info", category="service")
    yield
    log.info("shutting down")
    sync.stop()
    recorder.shutdown()
    devices.stop()


app = FastAPI(title="Fruit dataset collector", lifespan=lifespan)


# --------------------------------------------------------------- basic auth
@app.middleware("http")
async def basic_auth(request: Request, call_next):
    if config.APP_USER and config.APP_PASSWORD and request.url.path != "/api/health":
        hdr = request.headers.get("authorization", "")
        ok = False
        if hdr.lower().startswith("basic "):
            try:
                user, _, pw = base64.b64decode(hdr[6:]).decode().partition(":")
                ok = secrets.compare_digest(user, config.APP_USER) and secrets.compare_digest(pw, config.APP_PASSWORD)
            except (ValueError, UnicodeDecodeError):
                ok = False
        if not ok:
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="dataset"'})
    return await call_next(request)


@app.exception_handler(SessionError)
async def _session_error(_r, exc: SessionError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


@app.exception_handler(KeyError)
async def _key_error(_r, exc: KeyError):
    return JSONResponse({"detail": f"not found: {exc}"}, status_code=404)


# ------------------------------------------------------------------- status
@app.get("/api/health")
def health():
    return {"ok": True, "uptime_s": round(time.time() - devices.started_at),
            "devices": {k: v["state"] for k, v in devices.status().items()}}


@app.get("/api/status")
def status():
    th = devices["thermal"].latest()
    env = devices["env"].latest()
    return {
        "time": now_iso(),
        "simulate": config.SIMULATE,
        "uptime_s": round(time.time() - devices.started_at),
        "devices": devices.status(),
        "thermal": th.data["meta"] if th else None,
        "env": ({"temperature_c": env.data.get("temperature_c"), "humidity_pct": env.data.get("humidity_pct"),
                 "ts": env.ts, "age_s": round(time.time() - env.ts, 1)} if env else None),
        "disk": {"free_gb": round(disk_free_gb(config.DATASET_DIR), 1), "path": str(config.DATASET_DIR),
                 "min_free_gb": config.settings.get("storage").get("min_free_gb")},
        "sessions": [s.summary() for s in recorder.active()],
        "mail_configured": notifier.configured(),
        "thermal_alarm": devices.alarm,
        "sync": sync.status(),
    }


@app.get("/api/env/history")
def env_history(minutes: float = 60):
    minutes = min(max(minutes, 1), 1440)
    w = devices["env"]
    hist = getattr(w, "history", [])
    cut = time.time() - minutes * 60
    return [{"ts": t, "t": a, "h": b} for (t, a, b) in list(hist) if t >= cut]


@app.get("/api/thermal/history")
def thermal_history(minutes: float = 60):
    """[[ts, center, max, min, mean, roi_mean], ...] sampled every 2 s (24 h kept)."""
    minutes = min(max(minutes, 1), 1440)
    cut = time.time() - minutes * 60
    rows = [r for r in list(devices.thermal_history) if r[0] >= cut]
    step = max(1, len(rows) // 1500)
    return rows[::step]


@app.get("/api/thermal/temps")
def thermal_temps():
    """Latest displayed temperature map as int16 little-endian, value = round(°C * 50)."""
    got = devices.thermal_temps()
    if got is None:
        raise HTTPException(503, "no thermal frame")
    seq, temp = got
    data = np.clip(np.round(temp * 50.0), -32768, 32767).astype("<i2").tobytes()
    h, w = temp.shape
    return Response(data, media_type="application/octet-stream",
                    headers={"X-Width": str(w), "X-Height": str(h), "X-Scale": "50", "X-Seq": str(seq),
                             "Cache-Control": "no-store"})


# ------------------------------------------------------------------ devices
@app.post("/api/devices/{name}/restart")
def restart_device(name: str):
    devices[name].request_restart("requested from web UI")
    return {"ok": True}


@app.post("/api/thermal/{action}")
def thermal_action(action: str):
    if action not in ("shutter", "nuc", "flatfield", "flatfield_clear"):
        raise HTTPException(404)
    devices["thermal"].request_action(action)
    return {"ok": True}


@app.get("/api/rgb/controls")
def rgb_controls():
    w = devices["rgb"]
    return {"controls": w.controls(), "formats": w.formats(), "error": getattr(w, "control_error", ""),
            "saved": config.settings.get("rgb").get("controls", {})}


@app.get("/api/hardware")
def hardware():
    return {"video": list_video_devices(), "serial": list_serial_ports()}


async def _mjpeg(name: str, fps: float):
    boundary = b"--frame"
    last = None
    period = 1.0 / max(1.0, min(fps, 30.0))
    while True:
        jpg = await asyncio.to_thread(devices.preview_jpeg, name)
        if jpg is not None and jpg is not last:
            last = jpg
            yield boundary + b"\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n"
        await asyncio.sleep(period)


@app.get("/stream/{name}.mjpg")
async def stream(name: str, fps: float | None = None):
    if name not in ("rgb", "thermal"):
        raise HTTPException(404)
    fps = fps or float(config.settings.get("ui").get("preview_fps", 10))
    return StreamingResponse(_mjpeg(name, fps), media_type="multipart/x-mixed-replace; boundary=frame",
                             headers={"Cache-Control": "no-store"})


@app.get("/api/snapshot/{name}.jpg")
def snapshot(name: str):
    if name not in ("rgb", "thermal"):
        raise HTTPException(404)
    jpg = devices.preview_jpeg(name, quality=90)
    if jpg is None:
        raise HTTPException(503, "no frame")
    return Response(jpg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


# ----------------------------------------------------------------- settings
@app.get("/api/settings")
def get_settings():
    s = config.settings.get()
    s["notify"]["password_set"] = bool(config.SMTP_PASSWORD)
    return s


@app.put("/api/settings")
def put_settings(patch: dict = Body(...)):
    patch.get("notify", {}).pop("password_set", None)
    if "notify" in patch and isinstance(patch["notify"].get("recipients"), str):
        patch["notify"]["recipients"] = [r.strip() for r in patch["notify"]["recipients"].replace(";", ",").split(",") if r.strip()]
    return config.settings.update(patch)


@app.post("/api/notify/test")
def notify_test():
    ok, msg = notifier.send_test()
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "detail": msg}


# ------------------------------------------------------------- drive sync
@app.get("/api/sync")
def sync_status():
    return sync.status()


@app.post("/api/sync/run")
def sync_run(full: bool = False):
    sync.run_now(full=full)
    return sync.status()


@app.post("/api/sync/verify")
def sync_verify():
    """Compare local files with Drive in the background; result in /api/sync -> verify."""
    try:
        started = sync.verify()
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"started": started, **sync.status()}


@app.post("/api/sync/token")
def sync_token(body: dict = Body(...)):
    """Connect the Drive account: body.token = output of `rclone authorize "drive"`."""
    try:
        about = sync.install_token(str(body.get("token", "")), str(body.get("client_id", "")),
                                   str(body.get("client_secret", "")))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "quota": about}


@app.get("/api/notifications")
def notifications():
    return list(notifier.history)


@app.get("/api/logs")
def logs(lines: int = 300):
    p = config.LOG_DIR / "app.log"
    if not p.exists():
        return {"lines": []}
    with open(p, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - 400_000))
        data = f.read().decode("utf-8", "replace").splitlines()
    return {"lines": data[-lines:]}


# ----------------------------------------------------------------- sessions
@app.get("/api/sessions")
def list_sessions():
    return recorder.list()


@app.post("/api/sessions")
def create_session(cfg: dict = Body(...)):
    s = recorder.create(cfg)
    return s.detail()


@app.get("/api/sessions/{sid}")
def get_session(sid: str):
    s = recorder.get(sid)
    d = s.detail()
    d["size_bytes"] = dir_size_bytes(s.path)
    return d


@app.post("/api/sessions/{sid}/{action}")
def session_action(sid: str, action: str):
    s = recorder.get(sid)
    if action == "pause":
        s.pause()
    elif action == "resume":
        s.resume()
    elif action == "stop":
        s.stop()
        s.event("stopped by user")
        recorder.session_mail(s, "stopped", "Session stopped by user.")
    elif action == "capture":
        s.trigger("manual")
    elif action == "retake":
        s.retake_last()
    elif action == "restart":
        recorder.restart(sid)
    else:
        raise HTTPException(404, "unknown action")
    return s.detail()


@app.delete("/api/sessions/{sid}")
def delete_session(sid: str):
    recorder.delete(sid)
    return {"ok": True}


def _t(v: str | None) -> float | None:
    """Accept unix seconds or ISO local time."""
    if v in (None, ""):
        return None
    try:
        return float(v)
    except ValueError:
        t = parse_iso(v)
        if t is None:
            raise HTTPException(400, f"bad time: {v}")
        return t


@app.get("/api/sessions/{sid}/captures")
def captures(sid: str, offset: int = 0, limit: int = 60, order: str = "desc",
             start: str | None = None, end: str | None = None):
    s = recorder.get(sid)
    rows = dataset.in_range(dataset.read_rows(s.path / "manifest.csv"), _t(start), _t(end))
    if order == "desc":
        rows = rows[::-1]
    return {"total": len(rows), "rows": rows[offset:offset + limit]}


@app.get("/api/sessions/{sid}/timeline")
def timeline(sid: str, bins: int = 240):
    return dataset.timeline(recorder.get(sid), max(20, min(1000, bins)))


@app.get("/api/sessions/{sid}/events")
def session_events(sid: str, lines: int = 500):
    s = recorder.get(sid)
    p = s.path / "events.log"
    if not p.exists():
        return {"lines": []}
    return {"lines": p.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]}


def _safe_path(base: Path, rel: str) -> Path:
    p = (base / rel).resolve()
    if not str(p).startswith(str(base.resolve()) + os.sep):
        raise HTTPException(403)
    if not p.is_file():
        raise HTTPException(404)
    return p


@app.get("/api/sessions/{sid}/file/{rel:path}")
def session_file(sid: str, rel: str):
    s = recorder.get(sid)
    return FileResponse(_safe_path(s.path, rel))


@app.get("/api/sessions/{sid}/thumb/{rel:path}")
def session_thumb(sid: str, rel: str, w: int = 320):
    """Small preview of an image or a thermal .npy (rendered with a colormap)."""
    import cv2
    import numpy as np
    s = recorder.get(sid)
    p = _safe_path(s.path, rel)
    if p.suffix == ".npy":
        arr = np.load(p).astype(np.float32)
        norm = cv2.normalize(arr, None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)
        img = cv2.applyColorMap(norm, cv2.COLORMAP_INFERNO)
    else:
        img = cv2.imread(str(p))
        if img is None:
            raise HTTPException(415)
    scale = w / img.shape[1]
    interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_NEAREST
    img = cv2.resize(img, (w, max(1, int(img.shape[0] * scale))), interpolation=interp)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
    return Response(buf.tobytes(), media_type="image/jpeg", headers={"Cache-Control": "max-age=3600"})


@app.get("/api/sessions/{sid}/download.zip")
def download(sid: str, start: str | None = None, end: str | None = None):
    s = recorder.get(sid)
    t0, t1 = _t(start), _t(end)
    plan = dataset.export_plan(s, t0, t1)
    name = s.id if t0 is None and t1 is None else         f"{s.id}__{file_stamp(t0) if t0 else 'start'}__{file_stamp(t1) if t1 else 'end'}"
    return StreamingResponse(dataset.zip_stream(plan, name), media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="{name}.zip"'})


# ---------------------------------------------------------------------- ui
@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")
