"""Runtime configuration.

Two layers:
  * environment variables (paths, secrets, SMTP password) - set in .env, never in git
  * settings.json under DATA_DIR - everything editable from the web UI
"""
from __future__ import annotations

import copy
import logging
import os
import threading
from pathlib import Path
from typing import Any

from .util import atomic_write_json, deep_merge, mkdirs, read_json

log = logging.getLogger(__name__)

DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parent.parent / "data"))
DATASET_DIR = Path(os.environ.get("DATASET_DIR", DATA_DIR / "datasets"))
LOG_DIR = DATA_DIR / "logs"
CACHE_DIR = DATA_DIR / "cache"
SETTINGS_FILE = DATA_DIR / "settings.json"

SIMULATE = os.environ.get("SIMULATE", "0").lower() in ("1", "true", "yes")

SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "").replace(" ", "")
APP_USER = os.environ.get("APP_USER", "")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
INSTANCE_NAME = os.environ.get("INSTANCE_NAME", "fruit_collect")

DEFAULTS: dict[str, Any] = {
    "rgb": {
        "enabled": True,
        "device": "auto",          # "auto" or e.g. /dev/video0 or /dev/v4l/by-id/...
        "match": "Jieli|DV20|USB Composite",
        "width": 1280,
        "height": 720,
        "fps": 30,
        "fourcc": "MJPG",
        "rotate": 0,               # 0/90/180/270, applied before saving
        "flip": False,
        "controls": {},            # V4L2 controls, e.g. {"auto_exposure": 1, "exposure_time_absolute": 300}
    },
    "thermal": {
        "enabled": True,
        "fail_limit": 60,          # consecutive empty reads before a full reconnect
        # measurement (factory radiometric conversion, see vendor/uti120/processor.py)
        "emissivity": 0.95,        # 0.10-1.00; fruit skin / leaves ~0.95
        "ambient_mode": "env",     # env = reflected temperature from the TH10S, manual = ambient_temp
        "ambient_temp": 22.0,
        # automatic calibration (shutter closes, image freezes briefly)
        "auto_shutter": True,      # FPA-drift triggered shutter / NUC (APK logic)
        "cal_interval": 60,        # periodic shutter once warm: 0 (drift only) / 60 / 120 / 300 / 600 s
        # noise reduction (see devices/thermal_filters.py)
        "destripe": True,          # remove horizontal / vertical line noise
        "destripe_strength": 1.0,
        "avg_frames": 4,           # rolling temporal average
        "tff_std": 5,              # vendor motion-adaptive temporal filter (1-200)
        "spatial_sigma": 0.0,      # optional Gaussian smoothing
        "flatfield": True,         # use the captured fixed-pattern map if there is one
        # image
        "palette": 5,              # index into vendor PALETTES (5 = Inferno)
        "brightness": 0,           # -20..20 (native formula: +5 grey levels per step)
        "contrast": 128,           # 64..255, 128 = unity
        "color_mode": "auto",      # auto (1-99 percentile) | fixed
        "color_min": 15.0,
        "color_max": 40.0,
        "rotate": 0,
        "flip": False,
        # live view overlays (preview only, saved images stay clean)
        "ov_center": True,
        "ov_extremes": True,
        "smooth_view": True,       # bicubic upscaling of the preview (off = see real pixels)
        "probes": [],              # [[x, y], ...] normalised 0..1 in the displayed (rotated) image
        "roi": None,               # [x0, y0, x1, y1] normalised, or None
        "iso_enabled": False,      # isotherm highlight in the live view
        "iso_mode": "above",       # above | below
        "iso_threshold": 30.0,
        "iso_color": "#00ff66",
        # temperature alarm
        "alarm_enabled": False,
        "alarm_source": "max",     # center | max | min | mean | roi_mean | roi_max | probe1..probe10
        "alarm_high": 40.0,        # None = off
        "alarm_low": None,
        "alarm_hyst": 0.5,         # dead band before the alarm clears
        "alarm_email": True,
        "alarm_sound": True,       # browser beep while the page is open
    },
    "env": {
        "enabled": True,
        "port": "auto",            # "auto" or e.g. /dev/ttyUSB0
        "match": "FTDI|usb-",
        "baud": 9600,
        "address": 1,
        "poll_interval_s": 2.0,
    },
    "notify": {
        "enabled": True,
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 587,
        "smtp_user": os.environ.get("SMTP_USER", ""),
        "recipients": [r.strip() for r in os.environ.get("MAIL_TO", "").split(",") if r.strip()],
        "device_down_grace_s": 60,   # a device must be down this long before mailing
        "repeat_after_min": 60,      # re-send the same alert at most this often
        # which kinds of mail are sent (each can be switched off in the web UI)
        "events": {
            "device": True,          # camera / sensor down, recovered, driver thread hung
            "session": True,         # session started / completed / stopped
            "session_problem": True, # session failed, paused (disk), source missing, resumed after a restart
            "thermal_alarm": True,   # temperature alarm of the thermal camera
            "disk": True,            # low disk space on the server
            "service": True,         # service (re)started, e.g. after a reboot
            "drive": False,          # Google Drive upload problems (off: offline / rate limits are normal)
        },
    },
    "storage": {
        "min_free_gb": 5.0,          # sessions pause below this
        "warn_free_gb": 20.0,
    },
    "watchdog": {
        "stale_s": 15,               # online device without data this long -> forced reconnect
        "exit_on_hang_s": 120,       # a worker thread stuck this long -> exit, Docker restarts us
    },
    "ui": {
        "preview_fps": 10,
    },
    "sync": {                        # Google Drive upload of the whole dataset folder (app/sync.py)
        "enabled": True,
        "interval_min": 5,           # upload round every N minutes while online (and right when the network is back)
        "bwlimit": "",               # rclone bandwidth limit, e.g. "2M" (bytes/s), empty = unlimited
        "min_age_s": 30,             # binary files modified more recently are still being written: next round
        "transfers": 4,              # parallel uploads
        "live_every_min": 30,        # growing CSV/log files of a running session: re-upload at most this often
    },
}


CAL_INTERVALS = (0, 60, 120, 300, 600)


def _num(v, lo, hi, default, cast=float):
    try:
        return cast(min(hi, max(lo, cast(v))))
    except (TypeError, ValueError):
        return default


def sanitize_thermal(t: dict) -> dict:
    """Clamp thermal settings coming from the UI to the ranges the processor supports."""
    t = dict(t)
    d = DEFAULTS["thermal"]
    t["emissivity"] = round(_num(t.get("emissivity"), 0.1, 1.0, d["emissivity"]), 2)
    t["ambient_temp"] = round(_num(t.get("ambient_temp"), -40, 100, d["ambient_temp"]), 1)
    t["brightness"] = _num(t.get("brightness"), -20, 20, 0, int)
    t["contrast"] = _num(t.get("contrast"), 64, 255, 128, int)
    t["tff_std"] = _num(t.get("tff_std"), 1, 200, 5, int)
    t["avg_frames"] = _num(t.get("avg_frames"), 1, 32, 4, int)
    t["palette"] = _num(t.get("palette"), 0, 5, 5, int)
    if t.get("cal_interval") not in CAL_INTERVALS:
        t["cal_interval"] = min(CAL_INTERVALS, key=lambda v: abs(v - _num(t.get("cal_interval"), 0, 600, 60)))
    if t.get("rotate") not in (0, 90, 180, 270):
        t["rotate"] = 0
    probes = []
    for p in t.get("probes") or []:
        try:
            x, y = float(p[0]), float(p[1])
        except (TypeError, ValueError, IndexError):
            continue
        if 0 <= x <= 1 and 0 <= y <= 1:
            probes.append([round(x, 4), round(y, 4)])
    t["probes"] = probes[:10]
    r = t.get("roi")
    try:
        x0, y0, x1, y1 = (min(1.0, max(0.0, float(v))) for v in r)  # type: ignore[union-attr]
        t["roi"] = [round(min(x0, x1), 4), round(min(y0, y1), 4), round(max(x0, x1), 4), round(max(y0, y1), 4)]
    except (TypeError, ValueError):
        t["roi"] = None
    for k in ("alarm_high", "alarm_low"):
        t[k] = None if t.get(k) in (None, "") else _num(t.get(k), -50, 500, None)
    return t


def sanitize_sync(t: dict) -> dict:
    t = dict(t)
    t["enabled"] = bool(t.get("enabled"))
    t["interval_min"] = _num(t.get("interval_min"), 1, 1440, 5)
    t["min_age_s"] = _num(t.get("min_age_s"), 5, 3600, 30, int)
    t["transfers"] = _num(t.get("transfers"), 1, 16, 4, int)
    t["live_every_min"] = _num(t.get("live_every_min"), 5, 1440, 30)
    bw = str(t.get("bwlimit") or "").strip().upper()
    t["bwlimit"] = bw if bw and bw[0].isdigit() and all(c.isdigit() or c in ".KMG" for c in bw) else ""
    return t


class Settings:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        mkdirs(DATA_DIR)
        stored = read_json(SETTINGS_FILE, {}) or {}
        self._data = deep_merge(DEFAULTS, stored)
        self._data["thermal"] = sanitize_thermal(self._data["thermal"])
        self._data["sync"] = sanitize_sync(self._data["sync"])
        # old setting: "on_session_events" -> events.session
        old = (stored.get("notify") or {})
        if "on_session_events" in old and "session" not in (old.get("events") or {}):
            self._data["notify"]["events"]["session"] = bool(old["on_session_events"])
        self._data["notify"].pop("on_session_events", None)
        # env vars fill in blanks the UI has never set
        if not self._data["notify"].get("smtp_user") and os.environ.get("SMTP_USER"):
            self._data["notify"]["smtp_user"] = os.environ["SMTP_USER"]
        if not self._data["notify"].get("recipients") and os.environ.get("MAIL_TO"):
            self._data["notify"]["recipients"] = DEFAULTS["notify"]["recipients"]
        self._listeners: list = []

    def get(self, section: str | None = None) -> dict:
        with self._lock:
            if section is None:
                return copy.deepcopy(self._data)
            return copy.deepcopy(self._data.get(section, {}))

    def update(self, patch: dict) -> dict:
        with self._lock:
            old = copy.deepcopy(self._data)
            clean = {k: v for k, v in patch.items() if k in DEFAULTS and isinstance(v, dict)}
            self._data = deep_merge(self._data, clean)
            # V4L2 control sets are replaced, not merged (removing a key = back to camera default)
            if isinstance(clean.get("rgb", {}).get("controls"), dict):
                self._data["rgb"]["controls"] = dict(clean["rgb"]["controls"])
            self._data["thermal"] = sanitize_thermal(self._data["thermal"])
            self._data["sync"] = sanitize_sync(self._data["sync"])
            atomic_write_json(SETTINGS_FILE, self._data)
            new = copy.deepcopy(self._data)
        changed = [k for k in new if new.get(k) != old.get(k)]
        for fn in list(self._listeners):
            try:
                fn(changed, old, new)
            except Exception:  # listener problems must not break saving
                log.exception("settings listener failed")
        return new

    def on_change(self, fn) -> None:
        self._listeners.append(fn)


settings = Settings()
