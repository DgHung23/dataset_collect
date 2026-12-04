"""Owns the device workers and the watchdog.

Watchdog duties (every 2 s):
  * an "online" device whose data went stale -> force reconnect
  * a device down longer than the grace period -> e-mail alert (once, then
    at most every `repeat_after_min`), and a "recovered" mail when it is back
  * a worker thread that stopped heart-beating for `exit_on_hang_s` -> the
    process exits on purpose so Docker restarts the whole service; running
    sessions are resumed automatically on start-up
  * low disk space -> alert
"""
from __future__ import annotations

import logging
import os
import threading
import time

import cv2
import numpy as np

from .. import config
from ..notifier import notifier
from ..util import disk_free_gb, now_iso
from .base import DeviceWorker
from .env import EnvWorker, FakeEnvWorker
from .rgb import FakeRGBWorker, RGBWorker
from .thermal import FakeThermalWorker, ThermalWorker

log = logging.getLogger(__name__)

LABELS = {"rgb": "RGB camera", "thermal": "Thermal camera (UTi120)", "env": "TH10S temp/humidity sensor"}


class DeviceManager:
    def __init__(self) -> None:
        if config.SIMULATE:
            self.workers: dict[str, DeviceWorker] = {
                "rgb": FakeRGBWorker(), "thermal": FakeThermalWorker(), "env": FakeEnvWorker()}
        else:
            self.workers = {"rgb": RGBWorker(), "thermal": ThermalWorker(), "env": EnvWorker()}
        self._alerted: dict[str, bool] = {}
        self._stop = threading.Event()
        self._preview_cache: dict[str, tuple[int, bytes]] = {}
        self._preview_lock = threading.Lock()
        self.started_at = time.time()
        config.settings.on_change(self._on_settings)

    def __getitem__(self, name: str) -> DeviceWorker:
        return self.workers[name]

    def start(self) -> None:
        for w in self.workers.values():
            w.start()
        threading.Thread(target=self._watchdog, name="watchdog", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        for w in self.workers.values():
            w.stop()

    # settings that need the device to be re-opened; everything else applies live
    REOPEN_KEYS = {"rgb": ("device", "match", "width", "height", "fps", "fourcc"),
                   "thermal": (),
                   "env": ("port", "match", "baud", "address")}

    def _on_settings(self, changed: list[str], old: dict, new: dict) -> None:
        for name in changed:
            if name not in self.workers:
                continue
            keys = self.REOPEN_KEYS.get(name, ())
            if any(old[name].get(k) != new[name].get(k) for k in keys):
                self.workers[name].request_restart("settings changed")

    def status(self) -> dict:
        return {n: w.status() | {"label": LABELS[n]} for n, w in self.workers.items()}

    # --------------------------------------------------------------- preview
    def preview_jpeg(self, name: str, quality: int = 80) -> bytes | None:
        """JPEG of the newest frame, encoded once per frame and shared by all viewers."""
        w = self.workers[name]
        s = w.latest()
        if s is None:
            return None
        with self._preview_lock:
            cached = self._preview_cache.get(name)
            if cached and cached[0] == s.seq:
                return cached[1]
        if name == "rgb":
            img = s.data["image"]
            if img.shape[1] > 1280:
                scale = 1280 / img.shape[1]
                img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        elif name == "thermal":
            img = self._thermal_view(s.data)
        else:
            return None
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
        if not ok:
            return None
        data = buf.tobytes()
        with self._preview_lock:
            self._preview_cache[name] = (s.seq, data)
        return data

    @staticmethod
    def _thermal_view(d: dict) -> np.ndarray:
        color, temp = d["color"], d["temp"]
        scale = 5
        img = cv2.resize(color, (color.shape[1] * scale, color.shape[0] * scale), interpolation=cv2.INTER_CUBIC)
        h, w = temp.shape
        m = 2
        roi = temp[m:-m, m:-m]
        for fn, col in ((np.argmax, (255, 255, 255)), (np.argmin, (255, 200, 0))):
            yy, xx = np.unravel_index(fn(roi), roi.shape)
            p = ((xx + m) * scale + scale // 2, (yy + m) * scale + scale // 2)
            cv2.drawMarker(img, p, (0, 0, 0), cv2.MARKER_CROSS, 18, 4)
            cv2.drawMarker(img, p, col, cv2.MARKER_CROSS, 16, 2)
        c = (w * scale // 2, h * scale // 2)
        cv2.circle(img, c, 7, (0, 0, 0), 3)
        cv2.circle(img, c, 7, (255, 255, 255), 1)
        return img

    # -------------------------------------------------------------- watchdog
    def _watchdog(self) -> None:
        last_disk = 0.0
        while not self._stop.wait(2.0):
            try:
                self._check_devices()
                if time.time() - last_disk > 60:
                    last_disk = time.time()
                    self._check_disk()
            except Exception:  # the watchdog itself must never die
                log.exception("watchdog iteration failed")

    def _check_devices(self) -> None:
        wd = config.settings.get("watchdog")
        grace = float(config.settings.get("notify").get("device_down_grace_s", 60))
        hang = float(wd.get("exit_on_hang_s", 120))
        for name, w in self.workers.items():
            if not w.enabled():
                self._alerted.pop(name, None)
                continue
            hb_age = time.monotonic() - w.heartbeat
            if hang > 0 and hb_age > hang:
                msg = f"{LABELS[name]} worker thread hung for {hb_age:.0f}s - restarting service"
                log.critical(msg)
                notifier.notify("Service restart: device thread hung", msg, key=f"hang-{name}", level="error", force=True)
                time.sleep(3)  # give the mail queue a moment
                os._exit(3)    # Docker 'restart: unless-stopped' brings us back
            if w.state == "online":
                if self._alerted.get(name):
                    self._alerted[name] = False
                    notifier.clear_key(f"down-{name}")
                    notifier.notify(f"{LABELS[name]} recovered",
                                    f"{LABELS[name]} is back online at {now_iso()}.\nInfo: {w.info}",
                                    key=f"up-{name}", level="info", force=True)
                continue
            down_for = time.time() - (w.down_since or time.time())
            if down_for >= grace and not self._alerted.get(name):
                self._alerted[name] = True
                notifier.notify(
                    f"{LABELS[name]} is DOWN",
                    f"{LABELS[name]} has been unavailable for {down_for:.0f}s (state: {w.state}).\n"
                    f"Last error: {w.last_error or '-'}\n"
                    f"The service keeps retrying automatically (reconnect attempts so far: {w.errors}).\n"
                    f"Running sessions continue with the remaining devices unless they require all sources.\n"
                    "Check the USB cable / power of the device.",
                    key=f"down-{name}", level="error")

    def _check_disk(self) -> None:
        st = config.settings.get("storage")
        free = disk_free_gb(config.DATASET_DIR)
        if 0 <= free < float(st.get("warn_free_gb", 20)):
            notifier.notify("Low disk space",
                            f"Only {free:.1f} GB free on the dataset volume ({config.DATASET_DIR}).\n"
                            f"Sessions pause automatically below {st.get('min_free_gb')} GB.",
                            key="disk-low", level="warning")
