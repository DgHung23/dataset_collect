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
        "emissivity": 0.95,
        "palette": 5,              # index into vendor PALETTES (5 = Inferno)
        "auto_shutter": True,
        "fail_limit": 60,          # consecutive empty reads before a full reconnect
        "rotate": 0,
        "flip": False,
        # noise reduction (see devices/thermal_filters.py)
        "destripe": True,          # remove horizontal / vertical line noise
        "destripe_strength": 1.0,
        "avg_frames": 4,           # rolling temporal average
        "tff_std": 5,              # vendor motion-adaptive temporal filter (1-200)
        "spatial_sigma": 0.0,      # optional Gaussian smoothing
        "flatfield": True,         # use the captured fixed-pattern map if there is one
        "shutter_interval_s": 0,   # >0: force a dark-frame refresh this often
        # color rendering of the saved / displayed image
        "color_mode": "auto",      # auto (1-99 percentile) | fixed
        "color_min": 15.0,
        "color_max": 40.0,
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
        "on_session_events": True,   # start / finish / fail / resume mails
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
}


class Settings:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        mkdirs(DATA_DIR)
        stored = read_json(SETTINGS_FILE, {}) or {}
        self._data = deep_merge(DEFAULTS, stored)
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
