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
from .thermal_filters import ThermalFilter, colorize, fpn_from_frames, measure

log = logging.getLogger(__name__)

FRAME_W, FRAME_H, PIX_OFF = 120, 90, 360
FLATFIELD_FRAMES = 40
CAL_DONE_FRAMES = 3      # frames discarded after a shutter (sensor settling)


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
        # calibration bookkeeping (shown in the UI, used by the recorder's capture policy)
        self.calibrating = False
        self.cal_kind = ""
        self.cal_count = 0
        self.last_cal_end = 0.0
        self.last_cal_dur = 0.0
        self._cal_next: dict = {}
        # reflected/ambient temperature source (set by the DeviceManager: TH10S reading)
        self.ambient_provider = None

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
        d["calibration"] = calibration_status(self)
        return d

    def ambient(self, cfg: dict) -> tuple[float, str]:
        if cfg.get("ambient_mode", "env") == "env" and self.ambient_provider:
            try:
                v = self.ambient_provider()
            except Exception:  # never let the env sensor break the thermal loop
                v = None
            if v is not None:
                return float(v), "TH10S"
        return float(cfg.get("ambient_temp", 22.0)), "manual"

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
        self._calibrate("shutter")
        for _ in range(5):
            self.cam.request_frame()

        self.filter.load_fpn(_fpn_path(serial))
        self.info = {k: str(v) for k, v in info.items()}
        self.info["calibrated"] = self.calibrated
        self.info["resolution"] = f"{FRAME_W}x{FRAME_H}"

    def _calibrate(self, kind: str) -> None:
        """Shutter (dark-frame refresh), full NUC or post-range-switch refresh. The image freezes meanwhile."""
        self.calibrating, self.cal_kind = True, kind
        t0 = time.time()
        try:
            if kind == "nuc":
                self.cam.trigger_shutter()
                time.sleep(0.5)
            self._dark_capture()
            if self.shutter is not None and self.proc is not None:
                (self.shutter.did_nuc if kind == "nuc" else self.shutter.did_shutter)(self.proc.fpa_temp)
        finally:
            self.calibrating = False
            self.last_cal_end = time.time()
            self.last_cal_dur = round(self.last_cal_end - t0, 2)
            self.cal_count += 1
            log.debug("[thermal] %s done in %.2fs", kind, self.last_cal_dur)

    def _dark_capture(self) -> None:
        """Dark frame with the shutter closed.

        Faster variant from the reference web viewer (collect_dataset/uti120/web/engine.py):
        the vendor routine first reads 10 live frames only to learn the shutter / lens / FPA
        temperatures, which the processor already parsed from the last frame. Falls back to
        the vendor routine when those look implausible (e.g. right after connecting).
        """
        from ..vendor.uti120.constants import (FRAME_HEIGHT, FRAME_PIXELS, FRAME_SIZE, FRAME_WIDTH,
                                               PIXEL_OFFSET, STATUS_IDLE, STATUS_IMAGE_UPLOAD)
        cam, proc = self.cam, self.proc
        st, lt, ft = proc.shutter_temp, proc.lens_temp, proc.fpa_temp
        if 5.0 < st < 50.0 and 5.0 < lt < 80.0 and 5.0 < ft < 80.0:
            cam.set_run_status(STATUS_IDLE)
            time.sleep(0.1)
            cam.shutter_close()
            time.sleep(0.5)
            cam.set_run_status(STATUS_IMAGE_UPLOAD)
            time.sleep(0.3)
            for _ in range(8):                      # sensor settling after shutter close
                cam.request_frame()
                time.sleep(0.02)
            frames = []
            for _ in range(15):
                raw = cam.request_frame()
                if raw and len(raw) == FRAME_SIZE:
                    px = np.frombuffer(raw, dtype="<u2")[PIXEL_OFFSET:PIXEL_OFFSET + FRAME_PIXELS]
                    if len(px) == FRAME_PIXELS:
                        frames.append(px.reshape(FRAME_HEIGHT, FRAME_WIDTH).astype(np.float32))
                if len(frames) >= 5:
                    break
                time.sleep(0.02)
            dark = np.mean(frames, axis=0) if frames else None
            cam.set_run_status(STATUS_IDLE)
            time.sleep(0.1)
            cam.shutter_open()
            time.sleep(0.5)
            cam.set_run_status(STATUS_IMAGE_UPLOAD)
            time.sleep(0.2)
            sh_t, lens_t, fpa_t = st, lt, ft
        else:
            dark, sh_t, lens_t, fpa_t = cam.trigger_shutter_with_dark_capture()
        if dark is not None:
            proc.set_dark_frame(dark, sh_t, lens_t, fpa_t)
        else:
            cam.trigger_shutter()
        time.sleep(0.3)
        for _ in range(CAL_DONE_FRAMES):
            cam.request_frame()
        self.filter.reset()

    def read(self) -> dict | None:
        cfg = config.settings.get("thermal")
        act, self._pending = self._pending, None
        if act in ("shutter", "nuc"):
            self._calibrate(act)
            return None
        if act == "flatfield":
            self._calibrate("shutter")       # fresh offset first, then collect
            self._ff_frames = []
            self.flatfield_status = "collecting"

        raw = self.cam.request_frame()   # USBError propagates -> reconnect
        if raw is None:
            return None
        ts = time.time()
        self.proc.emissivity = float(cfg.get("emissivity", 0.95))
        ambient, ambient_src = self.ambient(cfg)
        self.proc.ambient_temp = ambient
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

        # automatic re-calibration (APK logic: FPA drift + periodic timer once warm)
        iv = int(cfg.get("cal_interval", 60) or 0)
        self.shutter.PERIODIC_INTERVAL = float(iv) if iv > 0 else 1e12
        if cfg.get("auto_shutter", True):
            action = self.shutter.check(self.proc.fpa_temp, self.proc.frame_counter)
            if action in ("nuc", "shutter"):
                self._calibrate(action)
        self._cal_next = self.shutter.time_until_next(self.proc.fpa_temp)
        self._cal_next["warm"] = (time.time() - self.shutter._start_time) >= self.shutter.PERIODIC_ENABLE_TIME
        new_range = self.proc.check_range_switch()
        if new_range is not None:
            pkg = self.proc.switch_range(new_range)
            self.cam.set_measure_range(pkg.sensor_gain, pkg.sensor_int, pkg.sensor_res)
            time.sleep(0.3)
            self._calibrate("range")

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
                "ambient_c": round(ambient, 2), "ambient_src": ambient_src,
                "emissivity": float(cfg.get("emissivity", 0.95)),
                "since_cal_s": round(ts - self.last_cal_end, 1) if self.last_cal_end else None,
            } | measure(temp, cfg),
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
        self._pending: str | None = None
        self.calibrating = False
        self.cal_kind = ""
        self.cal_count = 0
        self.last_cal_end = 0.0
        self.last_cal_dur = 0.0
        self._cal_next: dict = {"periodic_remaining": None, "shutter_drift_pct": 0.0, "nuc_drift_pct": 0.0,
                                "warm": True}
        self._last_auto = time.time()
        self.ambient_provider = None

    ambient = ThermalWorker.ambient

    def request_action(self, action: str) -> None:
        log.info("[thermal-sim] %s", action)
        if action in ("shutter", "nuc"):
            self._pending = action

    def status(self) -> dict:
        d = super().status()
        d["flatfield"] = {"active": False, "status": "simulated", "collecting": False}
        d["calibration"] = calibration_status(self)
        return d

    def _fake_cal(self, kind: str) -> None:
        self.calibrating, self.cal_kind = True, kind
        t0 = time.time()
        time.sleep(1.0)
        self.calibrating = False
        self.last_cal_end = time.time()
        self.last_cal_dur = round(self.last_cal_end - t0, 2)
        self.cal_count += 1
        self.filter.reset()

    def open(self) -> None:
        self.info = {"device": "simulated", "resolution": f"{FRAME_W}x{FRAME_H}", "calibrated": False}
        yy, xx = np.mgrid[0:FRAME_H, 0:FRAME_W]
        self._blob = np.exp(-(((xx - 60) / 22.0) ** 2 + ((yy - 45) / 18.0) ** 2))
        self._stripes = (np.random.randn(1, FRAME_W) * 0.09 + np.random.randn(FRAME_H, 1) * 0.09).astype(np.float32)

    def read(self) -> dict | None:
        cfg = config.settings.get("thermal")
        act, self._pending = self._pending, None
        iv = int(cfg.get("cal_interval", 60) or 0)
        if act or (cfg.get("auto_shutter", True) and iv and time.time() - self._last_auto >= iv):
            self._last_auto = time.time()
            self._fake_cal(act or "shutter")
            return None
        self._cal_next["periodic_remaining"] = max(0.0, iv - (time.time() - self._last_auto)) if iv else None
        ambient, ambient_src = self.ambient(cfg)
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
                                        "color_min_c": round(lo, 2), "color_max_c": round(hi, 2),
                                        "ambient_c": round(ambient, 2), "ambient_src": ambient_src,
                                        "emissivity": float(cfg.get("emissivity", 0.95)),
                                        "since_cal_s": round(t - self.last_cal_end, 1) if self.last_cal_end else None,
                                        } | measure(temp, cfg)}


def calibration_status(w) -> dict:
    n = getattr(w, "_cal_next", {}) or {}
    rem = n.get("periodic_remaining")
    return {"calibrating": bool(w.calibrating), "kind": w.cal_kind, "count": w.cal_count,
            "last_end": w.last_cal_end or None, "last_dur_s": w.last_cal_dur,
            "next_s": round(rem, 1) if rem is not None else None,
            "drift_pct": round(float(n.get("shutter_drift_pct", 0.0)), 1),
            "nuc_drift_pct": round(float(n.get("nuc_drift_pct", 0.0)), 1),
            "warm": bool(n.get("warm"))}
