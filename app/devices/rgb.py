"""USB webcam (UVC / V4L2) worker."""
from __future__ import annotations

import glob
import logging
import os
import re
import subprocess
import time

import cv2
import numpy as np

from .. import config
from .base import DeviceError, DeviceWorker

log = logging.getLogger(__name__)


def orient(img: np.ndarray, rotate: int, flip: bool) -> np.ndarray:
    if flip:
        img = cv2.flip(img, 1)
    r = int(rotate) % 360
    if r == 90:
        img = cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
    elif r == 180:
        img = cv2.rotate(img, cv2.ROTATE_180)
    elif r == 270:
        img = cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return img


def list_video_devices() -> list[dict]:
    """Capture-capable V4L2 nodes (index 0 of each physical camera)."""
    out = []
    for node in sorted(glob.glob("/sys/class/video4linux/video*")):
        dev = "/dev/" + os.path.basename(node)
        try:
            name = open(os.path.join(node, "name")).read().strip()
            index = int(open(os.path.join(node, "index")).read().strip())
        except (OSError, ValueError):
            continue
        out.append({"path": dev, "name": name, "index": index})
    for link in sorted(glob.glob("/dev/v4l/by-id/*")):
        real = os.path.realpath(link)
        for d in out:
            if d["path"] == real:
                d["by_id"] = link
    return out


_CTRL_RE = re.compile(r"^\s*(\w+)\s+0x[0-9a-f]+\s+\((\w+)\)\s*:\s*(.*)$")


def list_controls(dev: str) -> list[dict]:
    """Parse `v4l2-ctl --list-ctrls-menus` into [{name,type,min,max,step,default,value,inactive,menu}]."""
    try:
        out = subprocess.run(["v4l2-ctl", "-d", dev, "--list-ctrls-menus"], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    ctrls: list[dict] = []
    for line in out.splitlines():
        m = _CTRL_RE.match(line)
        if m:
            name, typ, rest = m.groups()
            c: dict = {"name": name, "type": typ, "menu": {}, "inactive": "inactive" in rest}
            for k, v in re.findall(r"(\w+)=(-?\d+)", rest):
                c[k] = int(v)
            ctrls.append(c)
        elif ctrls and re.match(r"^\s+(\d+): (.+)$", line):
            k, v = re.match(r"^\s+(\d+): (.+)$", line).groups()
            ctrls[-1]["menu"][k] = v.strip()
    return ctrls


def list_formats(dev: str) -> list[dict]:
    """[{fourcc, sizes: [{w, h, fps: [..]}]}] from `v4l2-ctl --list-formats-ext`."""
    try:
        out = subprocess.run(["v4l2-ctl", "-d", dev, "--list-formats-ext"], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    fmts: list[dict] = []
    for line in out.splitlines():
        m = re.search(r"\[\d+\]: '(\w+)'", line)
        if m:
            fmts.append({"fourcc": m.group(1), "sizes": []})
            continue
        m = re.search(r"Size: Discrete (\d+)x(\d+)", line)
        if m and fmts:
            fmts[-1]["sizes"].append({"w": int(m.group(1)), "h": int(m.group(2)), "fps": []})
            continue
        m = re.search(r"\(([\d.]+) fps\)", line)
        if m and fmts and fmts[-1]["sizes"]:
            fmts[-1]["sizes"][-1]["fps"].append(round(float(m.group(1)), 2))
    return fmts


def set_controls(dev: str, values: dict) -> str:
    """Apply V4L2 controls; auto_* switches first so manual values are accepted."""
    if not values:
        return ""
    items = sorted(values.items(), key=lambda kv: (not kv[0].startswith("auto"), kv[0]))
    errors = []
    for k, v in items:
        r = subprocess.run(["v4l2-ctl", "-d", dev, "-c", f"{k}={int(v)}"], capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            errors.append(f"{k}: {r.stderr.strip()[:80]}")
    return "; ".join(errors)


class RGBWorker(DeviceWorker):
    name = "rgb"
    fail_limit = 30

    def __init__(self) -> None:
        super().__init__()
        self.cap = None
        self.path = ""
        self._applied: dict = {}
        self._ctrl_check = 0.0
        self.control_error = ""

    def controls(self) -> list[dict]:
        return list_controls(self.path) if self.path else []

    def formats(self) -> list[dict]:
        return list_formats(self.path) if self.path else []

    def _sync_controls(self, force: bool = False) -> None:
        want = {k: v for k, v in (config.settings.get("rgb").get("controls") or {}).items() if v is not None}
        if not force and want == self._applied:
            return
        changed = want if force else {k: v for k, v in want.items() if self._applied.get(k) != v}
        self.control_error = set_controls(self.path, changed)
        self._applied = want

    def _resolve(self, cfg: dict) -> str:
        dev = str(cfg.get("device") or "auto")
        if dev != "auto":
            return dev
        devs = [d for d in list_video_devices() if d["index"] == 0]
        if not devs:
            raise DeviceError("no /dev/video* device found")
        pat = re.compile(cfg.get("match") or ".", re.I)
        for d in devs:
            if pat.search(d["name"]) or pat.search(d.get("by_id", "")):
                return d["path"]
        return devs[0]["path"]

    def open(self) -> None:
        cfg = config.settings.get("rgb")
        path = self._resolve(cfg)
        cap = cv2.VideoCapture(path, cv2.CAP_V4L2)
        if not cap.isOpened():
            cap.release()
            raise DeviceError(f"cannot open {path}")
        fourcc = (cfg.get("fourcc") or "").strip()
        if len(fourcc) == 4:
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*fourcc))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, int(cfg.get("width", 1280)))
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, int(cfg.get("height", 720)))
        cap.set(cv2.CAP_PROP_FPS, float(cfg.get("fps", 30)))
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        self.cap = cap
        self.path = os.path.realpath(path)
        self._applied = {}
        self._sync_controls(force=True)
        # the first frames after open can take a while (auto exposure)
        t0 = time.monotonic()
        while time.monotonic() - t0 < 8:
            ok, frame = cap.read()
            if ok and frame is not None:
                break
        else:
            raise DeviceError(f"{path} opened but delivers no frames")
        fcc = int(cap.get(cv2.CAP_PROP_FOURCC))
        self.info = {
            "device": path,
            "resolution": f"{frame.shape[1]}x{frame.shape[0]}",
            "fps_set": cap.get(cv2.CAP_PROP_FPS),
            "fourcc": "".join(chr((fcc >> 8 * i) & 0xFF) for i in range(4)) if fcc else "",
        }

    def read(self) -> dict | None:
        if time.monotonic() - self._ctrl_check > 0.5:   # live control changes from the UI
            self._ctrl_check = time.monotonic()
            self._sync_controls()
        ok, frame = self.cap.read()
        if not ok or frame is None:
            time.sleep(0.05)
            return None
        ts = time.time()
        cfg = config.settings.get("rgb")
        frame = orient(frame, cfg.get("rotate", 0), cfg.get("flip", False))
        return {"image": frame, "_ts": ts}

    def close(self) -> None:
        if self.cap is not None:
            try:
                self.cap.release()
            finally:
                self.cap = None


class FakeRGBWorker(DeviceWorker):
    """Synthetic camera for development without hardware (SIMULATE=1)."""
    name = "rgb"
    control_error = ""

    def formats(self) -> list[dict]:
        return [{"fourcc": "MJPG", "sizes": [{"w": 1920, "h": 1080, "fps": [30.0, 25.0]},
                                             {"w": 1280, "h": 720, "fps": [30.0, 25.0]},
                                             {"w": 640, "h": 480, "fps": [30.0]}]}]

    def controls(self) -> list[dict]:
        return [{"name": "brightness", "type": "int", "min": -127, "max": 127, "step": 1, "default": 0, "value": 0,
                 "menu": {}, "inactive": False},
                {"name": "auto_exposure", "type": "menu", "min": 0, "max": 3, "default": 3, "value": 3,
                 "menu": {"1": "Manual Mode", "3": "Aperture Priority Mode"}, "inactive": False}]

    def open(self) -> None:
        cfg = config.settings.get("rgb")
        self.w, self.h = int(cfg.get("width", 1280)), int(cfg.get("height", 720))
        self.fps_target = float(cfg.get("fps", 30))
        self.info = {"device": "simulated", "resolution": f"{self.w}x{self.h}"}
        self.t0 = time.time()
        self.base = np.zeros((self.h, self.w, 3), np.uint8)
        self.base[:] = (40, 90, 30)
        cv2.circle(self.base, (self.w // 2, self.h // 2), min(self.w, self.h) // 4, (30, 160, 230), -1)

    def read(self) -> dict | None:
        time.sleep(1.0 / self.fps_target)
        img = self.base.copy()
        t = time.time()
        x = int((np.sin(t - self.t0) * 0.4 + 0.5) * self.w)
        cv2.circle(img, (x, self.h // 4), 30, (255, 255, 255), -1)
        cv2.putText(img, time.strftime("%H:%M:%S") + f".{int(t * 1000) % 1000:03d}", (20, 50),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.4, (255, 255, 255), 3)
        return {"image": img, "_ts": t}
