"""USB webcam (UVC / V4L2) worker."""
from __future__ import annotations

import glob
import logging
import os
import re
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


class RGBWorker(DeviceWorker):
    name = "rgb"
    fail_limit = 30

    def __init__(self) -> None:
        super().__init__()
        self.cap = None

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
