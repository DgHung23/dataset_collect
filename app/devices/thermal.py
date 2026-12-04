"""UNI-T UTi120 Mobile thermal camera worker.

USB protocol, factory calibration and Y16 -> °C conversion come from the
vendored MIT driver in app/vendor/uti120 (github.com/diegosainz/uni-t-thermal-uti120).
This module runs the acquisition loop around it (the original loop is a PyQt
thread), adds reconnect handling and the noise filters in thermal_filters.py.
"""
from __future__ import annotations

import logging
import os
import struct
import time

import numpy as np

from .. import config
from ..util import mkdirs, own, own_tree
from .base import DeviceError, DeviceWorker
from .rgb import orient
from .thermal_filters import ThermalFilter, colorize, fpn_from_frames

log = logging.getLogger(__name__)

FRAME_W, FRAME_H, PIX_OFF = 120, 90, 360
FLATFIELD_FRAMES = 40


def _fpn_path(serial: str):
    return config.CACHE_DIR / f"flatfield_{serial or 'unknown'}.npy"


class ThermalWorker(DeviceWorker):
    name = "thermal"

    def __init__(self) -> None:
        super().__init__()
        self.cam = None
        self.proc = None
        self.shutter = None
        self._pending: str | None = None
        self.calibrated = False
        self.filter = ThermalFilter()
        self.serial = ""
        self._ff_frames: list[np.ndarray] | None = None
        self.flatfield_status = ""
        self._last_forced_shutter = time.time()

    @property
    def fail_limit(self) -> int:  # type: ignore[override]
        return int(config.settings.get("thermal").get("fail_limit", 60))

    # ------------------------------------------------------------ commands
    def request_action(self, action: str) -> None:
        if action not in ("shutter", "nuc", "flatfield", "flatfield_clear"):
            raise ValueError(action)
        if action == "flatfield_clear":
            p = _fpn_path(self.serial)
            if p.exists():
                p.unlink()
            self.filter.fpn = None
            self.flatfield_status = "cleared"
            return
        self._pending = action

    def status(self) -> dict:
        d = super().status()
        d["flatfield"] = {"active": self.filter.fpn is not None, "status": self.flatfield_status,
                          "collecting": self._ff_frames is not None}
        return d

    # ------------------------------------------------------------------ io
    def open(self) -> None:
        os.environ.setdefault("XDG_CACHE_HOME", str(config.CACHE_DIR))
        import usb.core  # noqa: F401  (import errors should surface as device errors)

        from ..vendor.uti120.calibration import (CalibrationPackage, load_calibration_cache,
                                                 save_calibration_cache)
        from ..vendor.uti120.camera import UTi120Camera
        from ..vendor.uti120.constants import STATUS_IDLE, STATUS_IMAGE_UPLOAD
        from ..vendor.uti120.processor import FrameProcessor
        from ..vendor.uti120.shutter_handler import ShutterHandler

        self.cam = UTi120Camera()
        if not self.cam.find_and_connect():
            raise DeviceError("UTi120 not found / cannot claim USB interfaces")
        info = self.cam.get_device_info()
        self.proc = FrameProcessor()
        self.shutter = ShutterHandler()

        pts = self.cam.read_calibration_points()
        if pts:
            self.proc.set_calibration(pts)

        serial = info.get("serial", "")
        self.serial = serial
        pkgs = load_calibration_cache(serial)
        if not pkgs:
            log.info("[thermal] downloading factory calibration (serial=%s)", serial)
            pkgs, raw = {}, {}
            for rid in (0, 1):
                data = self.cam.download_calibration_package(rid)
                if data:
                    try:
                        pkgs[rid] = CalibrationPackage(data=data)
                        raw[rid] = data
                    except (struct.error, ValueError, AssertionError) as e:
                        log.warning("[thermal] calibration %d parse failed: %s", rid, e)
            if raw:
                save_calibration_cache(serial, raw.get(0), raw.get(1))
                own_tree(config.CACHE_DIR)
        self.calibrated = bool(pkgs.get(0))
        if self.calibrated:
            self.proc.set_calibration_packages(pkgs.get(0), pkgs.get(1))
        else:
            log.warning("[thermal] no factory calibration - temperatures are approximate")

        self.cam.set_run_status(STATUS_IDLE)
        time.sleep(0.2)
        self.cam._drain_bulk()
        self.cam.set_run_status(STATUS_IMAGE_UPLOAD)
        time.sleep(0.3)
        self.cam.trigger_shutter()          # initial hardware NUC
        time.sleep(0.5)
        self.cam._drain_bulk()
        for _ in range(10):
            self.cam.request_frame()
            time.sleep(0.02)
        self._dark_capture()
        for _ in range(5):
            self.cam.request_frame()

        self.filter.load_fpn(_fpn_path(serial))
        self.info = {k: str(v) for k, v in info.items()}
        self.info["calibrated"] = self.calibrated
        self.info["resolution"] = f"{FRAME_W}x{FRAME_H}"

    def _dark_capture(self) -> None:
        dark, sh_t, lens_t, fpa_t = self.cam.trigger_shutter_with_dark_capture()
        if dark is not None:
            self.proc.set_dark_frame(dark, sh_t, lens_t, fpa_t)
        else:
            self.cam.trigger_shutter()
        time.sleep(0.3)
        for _ in range(3):
            self.cam.request_frame()
        self.filter.reset()
        self._last_forced_shutter = time.time()

    def _do_nuc(self) -> None:
        self.cam.trigger_shutter()
        time.sleep(0.5)
        self._dark_capture()
        self.shutter.did_nuc(self.proc.fpa_temp)

    def read(self) -> dict | None:
        cfg = config.settings.get("thermal")
        act, self._pending = self._pending, None
        if act == "shutter":
            self._dark_capture()
            self.shutter.did_shutter(self.proc.fpa_temp)
            return None
        if act == "nuc":
            self._do_nuc()
            return None
        if act == "flatfield":
            self._dark_capture()             # fresh offset first, then collect
            self._ff_frames = []
            self.flatfield_status = "collecting"

        raw = self.cam.request_frame()   # USBError propagates -> reconnect
        if raw is None:
            return None
        ts = time.time()
        self.proc.emissivity = float(cfg.get("emissivity", 0.95))
        self.proc.palette_idx = int(cfg.get("palette", 5))
        self.proc.set_tff_param(int(cfg.get("tff_std", 5)))
        if self.proc.process(raw) is None or self.proc._temp_map is None:
            return None
        temp_raw = np.asarray(self.proc._temp_map, dtype=np.float32).copy()
        y16 = np.frombuffer(raw, dtype="<u2")[PIX_OFF:PIX_OFF + FRAME_W * FRAME_H].reshape(FRAME_H, FRAME_W).copy()

        if self._ff_frames is not None:
            self._ff_frames.append(temp_raw)
            if len(self._ff_frames) >= FLATFIELD_FRAMES:
                fpn = fpn_from_frames(self._ff_frames)
                p = _fpn_path(self.serial)
                mkdirs(p.parent)
                np.save(p, fpn)
                own(p)
                self.filter.fpn = fpn
                self.filter.reset()
                self._ff_frames = None
                self.flatfield_status = f"captured (FPN std {float(fpn.std()):.3f} °C)"
                log.info("[thermal] flat-field captured, std=%.3f", float(fpn.std()))

        temp = self.filter.apply(temp_raw, cfg)

        # periodic re-calibration, like the reference viewer, plus an optional fixed interval
        forced = float(cfg.get("shutter_interval_s", 0) or 0)
        if forced > 0 and time.time() - self._last_forced_shutter >= forced:
            self._dark_capture()
            self.shutter.did_shutter(self.proc.fpa_temp)
        elif cfg.get("auto_shutter", True):
            action = self.shutter.check(self.proc.fpa_temp, self.proc.frame_counter)
            if action == "nuc":
                self._do_nuc()
            elif action == "shutter":
                self._dark_capture()
                self.shutter.did_shutter(self.proc.fpa_temp)
        new_range = self.proc.check_range_switch()
        if new_range is not None:
            pkg = self.proc.switch_range(new_range)
            self.cam.set_measure_range(pkg.sensor_gain, pkg.sensor_int, pkg.sensor_res)
            time.sleep(0.3)
            self._dark_capture()

        color, lo, hi = colorize(temp, cfg)
        rot, flip = cfg.get("rotate", 0), cfg.get("flip", False)
        if rot or flip:
            color, temp, y16 = orient(color, rot, flip), orient(temp, rot, flip), orient(y16, rot, flip)
        return {
            "_ts": ts,
            "color": color,
            "temp": temp,
            "y16": y16,
            "meta": _stats(temp) | {
                "fpa_c": round(float(self.proc.fpa_temp), 2),
                "lens_c": round(float(self.proc.lens_temp), 2),
                "shutter_c": round(float(self.proc.shutter_temp), 2),
                "range": "high" if self.proc.active_range == 1 else "low",
                "frame_counter": int(self.proc.frame_counter),
                "calibrated": self.calibrated,
                "color_min_c": round(lo, 2), "color_max_c": round(hi, 2),
            },
        }

    def close(self) -> None:
        if self.cam is not None:
            try:
                self.cam.close()
            finally:
                self.cam = None
        self.filter.reset()
        self._ff_frames = None


def _stats(temp: np.ndarray) -> dict:
    m = 2  # border pixels are noisy
    roi = temp[m:-m, m:-m]
    h, w = temp.shape
    return {
        "min_c": round(float(roi.min()), 2),
        "max_c": round(float(roi.max()), 2),
        "mean_c": round(float(roi.mean()), 2),
        "center_c": round(float(temp[h // 2, w // 2]), 2),
    }


class FakeThermalWorker(DeviceWorker):
    name = "thermal"

    def __init__(self) -> None:
        super().__init__()
        self.filter = ThermalFilter()

    def request_action(self, action: str) -> None:
        log.info("[thermal-sim] %s", action)

    def status(self) -> dict:
        d = super().status()
        d["flatfield"] = {"active": False, "status": "simulated", "collecting": False}
        return d

    def open(self) -> None:
        self.info = {"device": "simulated", "resolution": f"{FRAME_W}x{FRAME_H}", "calibrated": False}
        yy, xx = np.mgrid[0:FRAME_H, 0:FRAME_W]
        self._blob = np.exp(-(((xx - 60) / 22.0) ** 2 + ((yy - 45) / 18.0) ** 2))
        self._stripes = (np.random.randn(1, FRAME_W) * 0.09 + np.random.randn(FRAME_H, 1) * 0.09).astype(np.float32)

    def read(self) -> dict | None:
        cfg = config.settings.get("thermal")
        time.sleep(0.1)
        t = time.time()
        temp = (24 + 1.5 * self._blob + 0.3 * np.sin(t / 5) + self._stripes
                + np.random.randn(FRAME_H, FRAME_W) * 0.14).astype(np.float32)
        temp = self.filter.apply(temp, cfg)
        color, lo, hi = colorize(temp, cfg)
        y16 = ((temp + 273.15) * 100).astype(np.uint16)
        rot, flip = cfg.get("rotate", 0), cfg.get("flip", False)
        if rot or flip:
            color, temp, y16 = orient(color, rot, flip), orient(temp, rot, flip), orient(y16, rot, flip)
        return {"_ts": t, "color": color, "temp": temp, "y16": y16,
                "meta": _stats(temp) | {"fpa_c": 30.0, "lens_c": 29.0, "shutter_c": 29.5, "range": "low",
                                        "frame_counter": 0, "calibrated": False,
                                        "color_min_c": round(lo, 2), "color_max_c": round(hi, 2)}}
