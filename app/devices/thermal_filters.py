"""Noise reduction for the 120x90 microbolometer, applied to the °C map.

Measured on the real UTi120 (static scene): per-pixel temporal noise ~0.14 °C,
row/column stripes ~0.09 °C (std of per-line offsets). In a low-contrast scene
(fruit at room temperature, ~1-2 °C span) that is clearly visible as
horizontal/vertical lines.

Pipeline (sensor orientation, before rotation):
  1. flat-field   subtract a stored fixed-pattern map (captured on a uniform scene)
  2. destripe     remove per-column then per-row offsets, estimated robustly from the
                  high-pass residual (median of clipped residual) - zero-mean, so the
                  absolute temperature level is preserved
  3. temporal avg rolling mean of the last N frames (random noise / sqrt(N));
                  reset after shutter / NUC / range switch
  4. spatial      optional light Gaussian smoothing

Raw Y16 is never filtered; the saved temperature map is the filtered one, and the
filter settings are stored in session.json.
"""
from __future__ import annotations

import collections
import logging
from pathlib import Path

import cv2
import numpy as np

log = logging.getLogger(__name__)


def destripe(t: np.ndarray, strength: float = 1.0, iters: int = 2) -> np.ndarray:
    out = t.astype(np.float32, copy=True)
    for _ in range(iters):
        for axis in (0, 1):                       # 0 -> column offsets, 1 -> row offsets
            r = out - cv2.GaussianBlur(out, (0, 0), 2.5)
            thr = float(np.percentile(np.abs(r), 90)) or 1e-3
            off = np.median(np.clip(r, -thr, thr), axis=axis)
            off -= off.mean()                     # keep the absolute level
            if axis == 0:
                out -= strength * off[None, :]
            else:
                out -= strength * off[:, None]
    return out


def fpn_from_frames(frames: list[np.ndarray]) -> np.ndarray:
    """Fixed-pattern map from frames of a uniform scene: mean minus its low-pass."""
    m = np.mean(np.stack(frames).astype(np.float32), axis=0)
    fpn = m - cv2.GaussianBlur(m, (0, 0), 6)
    return (fpn - fpn.mean()).astype(np.float32)


class ThermalFilter:
    def __init__(self) -> None:
        self._buf: collections.deque = collections.deque(maxlen=32)
        self.fpn: np.ndarray | None = None

    def reset(self) -> None:
        """Call after shutter / NUC / range switch: old frames have a different offset."""
        self._buf.clear()

    def load_fpn(self, path: Path) -> None:
        try:
            self.fpn = np.load(path).astype(np.float32) if path.exists() else None
        except (OSError, ValueError):
            log.warning("cannot load flat-field map %s", path)
            self.fpn = None

    def apply(self, temp: np.ndarray, cfg: dict) -> np.ndarray:
        t = temp.astype(np.float32, copy=False)
        if cfg.get("flatfield", True) and self.fpn is not None and self.fpn.shape == t.shape:
            t = t - self.fpn
        if cfg.get("destripe", True):
            t = destripe(t, float(cfg.get("destripe_strength", 1.0)))
        n = max(1, min(32, int(cfg.get("avg_frames", 4))))
        if n > 1:
            if self._buf and self._buf[-1].shape != t.shape:
                self._buf.clear()
            self._buf.append(t)
            while len(self._buf) > n:
                self._buf.popleft()
            t = np.mean(np.stack(self._buf), axis=0)
        else:
            self._buf.clear()
        sigma = float(cfg.get("spatial_sigma", 0))
        if sigma > 0:
            t = cv2.GaussianBlur(t, (0, 0), sigma)
        return t.astype(np.float32)


def colorize(temp: np.ndarray, cfg: dict) -> tuple[np.ndarray, float, float]:
    """Palette image from °C. Fixed range keeps colors comparable over time."""
    from ..vendor.uti120.palettes import apply_palette
    if cfg.get("color_mode", "auto") == "fixed":
        lo, hi = float(cfg.get("color_min", 15)), float(cfg.get("color_max", 40))
    else:
        lo, hi = float(np.percentile(temp, 1)), float(np.percentile(temp, 99))
    if hi - lo < 0.5:
        mid = (hi + lo) / 2
        lo, hi = mid - 0.25, mid + 0.25
    norm = np.clip((temp - lo) / (hi - lo) * 255.0, 0, 255).astype(np.uint8)
    return apply_palette(norm, int(cfg.get("palette", 5))), lo, hi
