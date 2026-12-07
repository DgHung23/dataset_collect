"""Owns the device workers and the watchdog.

Watchdog duties (every 2 s):
  * an "online" device whose data went stale -> force reconnect
  * a device down longer than the grace period -> e-mail alert (once, then
    at most every `repeat_after_min`), and a "recovered" mail when it is back
  * a worker thread that stopped heart-beating for `exit_on_hang_s` -> the
    process exits on purpose so Docker restarts the whole service; running
    sessions are resumed automatically on start-up
  * low disk space -> alert
  * thermal temperature alarm (high / low threshold with hysteresis) -> e-mail + event
It also keeps a 24 h history of the thermal readings (center / max / min / mean / ROI).
"""
from __future__ import annotations

import collections
import logging
import os
import threading
import time
from typing import Callable

import cv2
import numpy as np

from .. import config
from ..notifier import notifier
from ..util import disk_free_gb, now_iso
from .base import DeviceWorker
from .env import EnvWorker, FakeEnvWorker
from .rgb import FakeRGBWorker, RGBWorker
from .thermal import FakeThermalWorker, ThermalWorker
from .thermal_filters import roi_box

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
        self.workers["thermal"].ambient_provider = self._env_temperature  # type: ignore[attr-defined]
        self.thermal_history: collections.deque = collections.deque(maxlen=43200)  # 24 h at 2 s
        self.alarm: dict = {"active": False}
        self.event_sinks: list[Callable[[str, str], None]] = []   # recorder: write to active sessions

    def _env_temperature(self) -> float | None:
        s = self.workers["env"].latest(max_age=60)
        return s.data.get("temperature_c") if s else None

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
        """Live-view rendering: upscaled palette image + overlays. Saved files never get these."""
        cfg = config.settings.get("thermal")
        color, temp, meta = d["color"], d["temp"], d.get("meta", {})
        h, w = temp.shape
        scale = 5
        if cfg.get("iso_enabled"):
            thr = float(cfg.get("iso_threshold", 30))
            mask = temp >= thr if cfg.get("iso_mode", "above") == "above" else temp <= thr
            if mask.any():
                hx = str(cfg.get("iso_color", "#00ff66")).lstrip("#")
                try:
                    rgb = tuple(int(hx[i:i + 2], 16) for i in (0, 2, 4))
                except ValueError:
                    rgb = (0, 255, 102)
                color = color.copy()
                color[mask] = (0.35 * color[mask] + 0.65 * np.array(rgb[::-1])).astype(np.uint8)
        interp = cv2.INTER_CUBIC if cfg.get("smooth_view", True) else cv2.INTER_NEAREST
        img = cv2.resize(color, (w * scale, h * scale), interpolation=interp)
        font = cv2.FONT_HERSHEY_SIMPLEX

        def label(text: str, p: tuple[int, int], col=(255, 255, 255)) -> None:
            x = min(max(2, p[0]), w * scale - 8 * len(text) - 4)
            y = min(max(14, p[1]), h * scale - 4)
            cv2.putText(img, text, (x, y), font, 0.42, (0, 0, 0), 3, cv2.LINE_AA)
            cv2.putText(img, text, (x, y), font, 0.42, col, 1, cv2.LINE_AA)

        if cfg.get("ov_extremes", True):
            m = 2
            roi = temp[m:-m, m:-m]
            for fn, col in ((np.argmax, (255, 255, 255)), (np.argmin, (255, 200, 0))):
                yy, xx = np.unravel_index(fn(roi), roi.shape)
                p = ((xx + m) * scale + scale // 2, (yy + m) * scale + scale // 2)
                cv2.drawMarker(img, p, (0, 0, 0), cv2.MARKER_CROSS, 18, 4)
                cv2.drawMarker(img, p, col, cv2.MARKER_CROSS, 16, 2)
        if cfg.get("ov_center", True):
            c = (w * scale // 2, h * scale // 2)
            cv2.circle(img, c, 7, (0, 0, 0), 3)
            cv2.circle(img, c, 7, (255, 255, 255), 1)
        box = roi_box(cfg.get("roi"), temp.shape)
        if box:
            x0, y0, x1, y1 = (v * scale for v in box)
            cv2.rectangle(img, (x0, y0), (x1 - 1, y1 - 1), (0, 0, 0), 3)
            cv2.rectangle(img, (x0, y0), (x1 - 1, y1 - 1), (80, 255, 80), 1)
            r = meta.get("roi")
            if r:
                label(f"ROI {r['mean_c']:.1f} ({r['min_c']:.1f}-{r['max_c']:.1f})", (x0 + 3, y0 - 5 if y0 > 18 else y1 + 14),
                      (160, 255, 160))
        for i, (p, v) in enumerate(zip(cfg.get("probes") or [], meta.get("probes_c") or []), 1):
            px = (int(min(w - 1, p[0] * w) * scale + scale // 2), int(min(h - 1, p[1] * h) * scale + scale // 2))
            cv2.circle(img, px, 5, (0, 0, 0), 3)
            cv2.circle(img, px, 5, (255, 255, 0), 1)
            label(f"P{i} {v:.1f}", (px[0] + 8, px[1] - 6), (255, 255, 160))
        return img

    def thermal_temps(self) -> tuple[int, np.ndarray] | None:
        s = self.workers["thermal"].latest(max_age=10)
        if s is None:
            return None
        return s.seq, s.data["temp"]

    # -------------------------------------------------------------- watchdog
    def _watchdog(self) -> None:
        last_disk = 0.0
        while not self._stop.wait(2.0):
            try:
                self._sample_thermal()
            except Exception:
                log.exception("thermal history / alarm failed")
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
                notifier.notify("Service restart: device thread hung", msg, key=f"hang-{name}", level="error", force=True,
                                category="device")
                time.sleep(3)  # give the mail queue a moment
                os._exit(3)    # Docker 'restart: unless-stopped' brings us back
            if w.state == "online":
                if self._alerted.get(name):
                    self._alerted[name] = False
                    notifier.clear_key(f"down-{name}")
                    notifier.notify(f"{LABELS[name]} recovered",
                                    f"{LABELS[name]} is back online at {now_iso()}.\nInfo: {w.info}",
                                    key=f"up-{name}", level="info", force=True, category="device")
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
                    key=f"down-{name}", level="error", category="device")

    def _check_disk(self) -> None:
        st = config.settings.get("storage")
        free = disk_free_gb(config.DATASET_DIR)
        if 0 <= free < float(st.get("warn_free_gb", 20)):
            notifier.notify("Low disk space",
                            f"Only {free:.1f} GB free on the dataset volume ({config.DATASET_DIR}).\n"
                            f"Sessions pause automatically below {st.get('min_free_gb')} GB.",
                            key="disk-low", level="warning", category="disk")

    # ----------------------------------------------------- thermal history / alarm
    def _sample_thermal(self) -> None:
        s = self.workers["thermal"].latest(max_age=5)
        if s is None:
            return
        m = s.data["meta"]
        r = m.get("roi") or {}
        self.thermal_history.append((round(s.ts, 2), m.get("center_c"), m.get("max_c"), m.get("min_c"),
                                     m.get("mean_c"), r.get("mean_c")))
        self._check_alarm(m)

    @staticmethod
    def alarm_value(meta: dict, source: str) -> float | None:
        if source in ("center", "max", "min", "mean"):
            return meta.get(f"{source}_c")
        if source.startswith("roi_"):
            return (meta.get("roi") or {}).get(source[4:] + "_c")
        if source.startswith("probe"):
            try:
                return (meta.get("probes_c") or [])[int(source[5:]) - 1]
            except (ValueError, IndexError):
                return None
        return None

    def _check_alarm(self, meta: dict) -> None:
        cfg = config.settings.get("thermal")
        if not cfg.get("alarm_enabled"):
            self.alarm = {"active": False}
            return
        src = cfg.get("alarm_source", "max")
        v = self.alarm_value(meta, src)
        if v is None:
            return
        hi, lo, hyst = cfg.get("alarm_high"), cfg.get("alarm_low"), float(cfg.get("alarm_hyst", 0.5) or 0)
        a = self.alarm
        kind = None
        if a.get("active"):
            k = a.get("kind")
            still = (k == "high" and hi is not None and v > hi - hyst) or (k == "low" and lo is not None and v < lo + hyst)
            kind = k if still else None
        if kind is None:
            if hi is not None and v >= hi:
                kind = "high"
            elif lo is not None and v <= lo:
                kind = "low"
        if kind and not a.get("active"):
            lim = hi if kind == "high" else lo
            msg = f"Thermal alarm: {src} = {v:.2f} °C {'≥' if kind == 'high' else '≤'} {lim} °C"
            log.warning(msg)
            self._emit(msg, "warning")
            if cfg.get("alarm_email", True):
                notifier.notify(f"Thermal alarm ({kind})", f"{msg}\nTime: {now_iso()}\nAmbient: {meta.get('ambient_c')} °C",
                                key="thermal-alarm", level="warning", category="thermal_alarm")
            self.alarm = {"active": True, "kind": kind, "source": src, "value": v, "limit": lim, "since": time.time()}
        elif kind:
            a["value"] = v
        elif a.get("active"):
            msg = f"Thermal alarm cleared: {src} = {v:.2f} °C"
            log.info(msg)
            self._emit(msg, "info")
            notifier.clear_key("thermal-alarm")
            self.alarm = {"active": False, "last": {"kind": a.get("kind"), "ended": time.time()}}

    def _emit(self, msg: str, level: str) -> None:
        for fn in list(self.event_sinks):
            try:
                fn(msg, level)
            except Exception:
                log.exception("event sink failed")
