"""Recording sessions.

A session is one folder under DATASET_DIR:

    <id>/
      session.json          config + live state (atomic writes)
      timestamp.csv         one row per capture: unified time + path of the rgb / thermal / env data
      manifest.csv          one row per synchronized capture (snapshot/interval/burst), all details
      env.csv               continuous temperature / humidity log for the whole session
      events.log            human readable log: start, pauses, device problems, resumes
      rgb/<day>/            <stem>.jpg            stem = <index>_<YYYY-mm-dd_HH-MM-SS.mmm> (unified time)
      thermal/<day>/        <stem>_temp.npy (float32 °C), <stem>_raw.npy (uint16 Y16), <stem>_color.png
      env/<day>/            <stem>.json           temperature / humidity reading of that capture
      stream/               (stream mode) rgb frames / video segments, thermal chunks, index CSVs

Modes
  snapshot  capture only when triggered (button, Space key, API)
  interval  one synchronized capture every N seconds (time-lapse)
  burst     K captures spaced M ms apart, repeated every N seconds (sequence)
  stream    continuous recording of every source at a target FPS

Failover
  * state + counters are persisted; on service start every session that was
    running / scheduled / waiting is resumed (indices continue from manifest)
  * a missing device only skips that source (or the whole capture with
    require_all) and is retried; alerts are mailed via the notifier
  * low disk space pauses the session; it continues by itself once space is back
  * files are written atomically, so a crash never leaves half-written images
"""
from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import re
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from . import config
from .devices.manager import DeviceManager
from .notifier import notifier
from .timefmt import day_folder, file_stamp, jpeg_add_exif, png_add_text, png_time_meta, time_columns, tz_info
from .util import (atomic_write_bytes, atomic_write_json, disk_free_gb, mkdirs, now_iso, own, parse_iso,
                   read_json, safe_name)

log = logging.getLogger(__name__)

SOURCES = ("rgb", "thermal", "env")
# grab order of one capture: RGB and env first, at the capture's unified time; thermal last
# because it may have to wait for a shutter calibration to finish
GRAB_ORDER = ("rgb", "env", "thermal")
MODES = ("snapshot", "interval", "burst", "stream")
ACTIVE = ("scheduled", "running", "waiting", "paused")
RESUMABLE = ("scheduled", "running", "waiting")

TIME_COLS = ["timestamp", "unix_ts", "utc", "date", "time", "hour_of_day", "elapsed_s", "day_index", "dt_prev_s"]
MANIFEST_COLS = [
    "index", *TIME_COLS, "label", "trigger", "burst_id", "burst_pos",
    "rgb_file", "rgb_ts", "rgb_skew_ms",
    "thermal_temp_file", "thermal_raw_file", "thermal_color_file", "thermal_tiff_file", "thermal_csv_file",
    "thermal_ts", "thermal_skew_ms",
    "thermal_min_c", "thermal_max_c", "thermal_mean_c", "thermal_center_c", "thermal_fpa_c",
    "thermal_roi_mean_c", "thermal_roi_min_c", "thermal_roi_max_c", "thermal_probes_c",
    "thermal_ambient_c", "thermal_emissivity", "thermal_since_cal_s", "thermal_note",
    "env_file", "env_ts", "env_temperature_c", "env_humidity_pct",
    "missing",
]
# timestamp.csv: the one table that ties the three data sources of a capture to a single time.
# timestamp / unix_ts = the unified capture time (also in every file name); *_offset_s = when that
# source's data was really taken relative to it (thermal is > 0 when it waited for a calibration)
TS_COLS = ["index", "timestamp", "unix_ts", "rgb", "thermal", "env",
           "rgb_offset_s", "thermal_offset_s", "env_offset_s", "missing", "note"]
THERMAL_PRIMARY = ("thermal_temp_file", "thermal_tiff_file", "thermal_csv_file", "thermal_raw_file", "thermal_color_file")
ENV_COLS = ["timestamp", "unix_ts", "utc", "date", "time", "hour_of_day", "elapsed_s", "day_index",
            "temperature_c", "humidity_pct"]
STREAM_COLS = ["frame", "timestamp", "unix_ts", "utc", "time", "hour_of_day", "elapsed_s", "file", "frame_in_file"]

DEFAULT_SESSION: dict[str, Any] = {
    "name": "",
    "label": "",
    "notes": "",
    "sources": {"rgb": True, "thermal": True, "env": True},
    "mode": "interval",
    "interval_s": 60.0,
    "burst_count": 5,
    "burst_gap_ms": 500,
    "stream_fps": {"rgb": 10, "thermal": 8},
    "stream_rgb_format": "jpg",        # jpg (one file per frame) | video (segmented .mkv)
    "stream_thermal_color_video": True,
    "segment_s": 300,
    "env_log_interval_s": 0,           # 0 = every sensor reading
    "start_at": None,                  # ISO local time or null = now
    "stop": {"type": "manual", "duration_min": 60, "count": 100, "until": None},
    "window": {"enabled": False, "start": "06:00", "end": "18:00"},
    "rgb_format": "jpg",
    "jpg_quality": 95,
    "thermal_save": {"temp_npy": True, "raw_npy": True, "color_png": True, "tiff": False, "csv": False,
                     "color_scale": 1,          # PNG upscale factor (1 = native 120x90)
                     "color_smooth": True,      # bicubic when upscaling
                     "color_overlay": False},   # burn time / center / min / max / color bar into the PNG
    # what to do when a capture falls on a shutter calibration (image frozen ~1-3 s)
    "thermal_cal_policy": "wait",      # wait (for a fresh, settled frame) | skip | use_last (flagged)
    "thermal_cal_wait_s": 10,
    "thermal_shutter_before": False,   # run a shutter calibration right before each capture
    "sync_tolerance_ms": 300,
    "require_all": False,
    "retries": 3,
}


class SessionError(ValueError):
    pass


_SERVICE_T0 = time.monotonic()


def next_slot(anchor: float, interval: float, t: float) -> float:
    """First grid time anchor + k*interval (k >= 0) that is >= t."""
    if interval <= 0 or t <= anchor:
        return anchor
    return anchor + math.ceil((t - anchor) / interval - 1e-9) * interval


def validate_config(raw: dict) -> dict:
    cfg = _merge(DEFAULT_SESSION, raw or {})
    if cfg["mode"] not in MODES:
        raise SessionError(f"mode must be one of {MODES}")
    if not any(cfg["sources"].get(s) for s in SOURCES):
        raise SessionError("select at least one source")
    if cfg["mode"] == "stream" and not (cfg["sources"].get("rgb") or cfg["sources"].get("thermal") or cfg["sources"].get("env")):
        raise SessionError("stream needs a source")
    cfg["interval_s"] = float(cfg["interval_s"])
    if cfg["mode"] == "interval" and cfg["interval_s"] < 0.2:
        raise SessionError("interval must be >= 0.2 s")
    if cfg["mode"] == "burst":
        cfg["burst_count"] = int(cfg["burst_count"])
        cfg["burst_gap_ms"] = int(cfg["burst_gap_ms"])
        if not 1 <= cfg["burst_count"] <= 1000:
            raise SessionError("burst count must be 1..1000")
        if cfg["interval_s"] < 0:
            raise SessionError("interval must be >= 0")
    st = cfg["stop"]
    if st["type"] not in ("manual", "duration", "count", "until"):
        raise SessionError("invalid stop type")
    if st["type"] == "count" and cfg["mode"] in ("stream",):
        raise SessionError("count stop is not available for stream mode")
    if st["type"] == "until" and not parse_iso(st.get("until")):
        raise SessionError("invalid stop time")
    if cfg.get("start_at") and parse_iso(cfg["start_at"]) is None:
        raise SessionError("invalid start time")
    if cfg["window"].get("enabled"):
        for k in ("start", "end"):
            if not re.fullmatch(r"\d{1,2}:\d{2}", str(cfg["window"].get(k, ""))):
                raise SessionError("window times must be HH:MM")
    if cfg["rgb_format"] not in ("jpg", "png"):
        raise SessionError("rgb_format must be jpg or png")
    cfg["jpg_quality"] = int(min(100, max(50, int(cfg["jpg_quality"]))))
    if cfg["thermal_cal_policy"] not in ("wait", "skip", "use_last"):
        raise SessionError("thermal_cal_policy must be wait, skip or use_last")
    cfg["thermal_cal_wait_s"] = float(min(60, max(1, float(cfg["thermal_cal_wait_s"]))))
    sc = int(cfg["thermal_save"].get("color_scale", 1) or 1)
    cfg["thermal_save"]["color_scale"] = sc if sc in (1, 2, 4, 6, 8, 12, 16) else 1
    return cfg


def _merge(base: dict, patch: dict) -> dict:
    out = dict(base)
    for k, v in patch.items():
        if k not in base:
            continue
        if isinstance(base[k], dict) and isinstance(v, dict):
            out[k] = _merge(base[k], v)
        else:
            out[k] = v
    return out


def _in_window(win: dict, now: float | None = None) -> bool:
    if not win.get("enabled"):
        return True
    t = datetime.fromtimestamp(now or time.time())
    cur = t.hour * 60 + t.minute
    sh, sm = map(int, win["start"].split(":"))
    eh, em = map(int, win["end"].split(":"))
    s, e = sh * 60 + sm, eh * 60 + em
    return s <= cur < e if s <= e else (cur >= s or cur < e)  # supports overnight windows


class Session:
    def __init__(self, sid: str, path: Path, cfg: dict, state: dict, devices: DeviceManager, mgr: "Recorder") -> None:
        self.id = sid
        self.path = path
        self.cfg = cfg
        self.state = state
        self.dev = devices
        self.mgr = mgr
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop_req = threading.Event()
        self._manual: list[str] = []          # queued manual triggers
        self._thread: threading.Thread | None = None
        self._env_thread: threading.Thread | None = None
        self._missing_streak: dict[str, int] = {s: 0 for s in SOURCES}
        self._next_index = self._scan_next_index()
        self._last_save = 0.0
        self._csv_headers: dict[Path, list[str]] = {}
        self._notes: dict[str, str] = {}
        self._prev_cap_ts = parse_iso(state.get("last_capture_at"))
        self._recorders: dict[str, "_StreamWriter"] = {}
        # stream mode: newest written frame of each source -> (ts, "file#position"), for timestamp.csv
        self._stream_ref: dict[str, tuple[float, str]] = {}

    # ----------------------------------------------------------- persistence
    def to_json(self) -> dict:
        return {"id": self.id, "config": self.cfg, "state": self.state}

    def save(self, force: bool = True) -> None:
        if not force and time.time() - self._last_save < 2:
            return
        self._last_save = time.time()
        with self._lock:
            atomic_write_json(self.path / "session.json", self.to_json())

    def event(self, msg: str, level: str = "info") -> None:
        line = f"{now_iso()} [{level.upper()}] {msg}\n"
        log.log(logging.WARNING if level != "info" else logging.INFO, "[session %s] %s", self.id, msg)
        p = self.path / "events.log"
        new = not p.exists()
        with open(p, "a", encoding="utf-8") as f:
            f.write(line)
        if new:
            own(p)
        with self._lock:
            ev = self.state.setdefault("recent_events", [])
            ev.insert(0, line.strip())
            del ev[30:]

    def _scan_next_index(self) -> int:
        """Next capture index = highest index in manifest/rgb/thermal + 1 (crash safe)."""
        hi = 0
        mf = self.path / "manifest.csv"
        if mf.exists():
            try:
                with open(mf, newline="", encoding="utf-8") as f:
                    for row in csv.DictReader(f):
                        try:
                            hi = max(hi, int(row["index"]))
                        except (KeyError, ValueError):
                            pass
            except OSError:
                pass
        for sub in ("rgb", "thermal", "env"):
            for _root, _dirs, files in os.walk(self.path / sub):
                for fn in files:
                    m = re.match(r"(\d+)", fn)
                    if m:
                        hi = max(hi, int(m.group(1)))
        return hi + 1

    @property
    def t0(self) -> float | None:
        """Time origin of the session (first real start); elapsed_s / day_index count from here."""
        v = self.state.get("t0_unix")
        if v:
            return float(v)
        return parse_iso(self.state.get("started_at"))

    def time_cols(self, ts: float, prev: float | None = None) -> dict:
        return {"timestamp": now_iso(ts), "unix_ts": f"{ts:.3f}", **time_columns(ts, self.t0, prev)}

    def _set(self, **kw) -> None:
        with self._lock:
            self.state.update(kw)
        self.save(force=True)

    # ---------------------------------------------------------------- control
    def join_threads(self, timeout: float = 5.0) -> None:
        self._stop_req.set()
        self._wake.set()
        for t in (self._thread, self._env_thread):
            if t and t.is_alive() and t is not threading.current_thread():
                t.join(timeout)

    def start_thread(self) -> None:
        self.join_threads()
        self._stop_req.clear()
        self._wake.clear()
        self._thread = threading.Thread(target=self._run_safe, name=f"session-{self.id}", daemon=True)
        self._thread.start()
        if self.cfg["sources"].get("env"):
            self._env_thread = threading.Thread(target=self._env_logger, name=f"envlog-{self.id}", daemon=True)
            self._env_thread.start()

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def stop(self, reason: str = "stopped by user") -> None:
        self._set(status="stopped", ended_at=now_iso(), end_reason=reason)
        self._stop_req.set()
        self._wake.set()

    def pause(self) -> None:
        if self.state["status"] in ("running", "waiting", "scheduled"):
            self._set(status="paused", pause_reason="user")
            self.event("paused by user")
            self._wake.set()

    def resume(self) -> None:
        if self.state["status"] == "paused":
            self._set(status="running", pause_reason=None)
            self.event("resumed by user")
            self._wake.set()

    def trigger(self, kind: str = "manual") -> None:
        if self.state["status"] not in ("running", "waiting"):
            raise SessionError(f"session is {self.state['status']}")
        if self.cfg["mode"] == "stream":
            raise SessionError("manual capture is not available in stream mode")
        with self._lock:
            self._manual.append(kind)
        self._wake.set()

    def retake_last(self) -> None:
        """Delete the newest capture (files + manifest row) and capture again."""
        if self.cfg["mode"] == "stream":
            raise SessionError("retake is not available in stream mode")
        self._drop_last("retake")
        self.trigger("retake")

    def _drop_last(self, why: str, only_index: int | None = None) -> int | None:
        """Delete the newest capture (files, manifest and timestamp.csv rows). Returns its index."""
        with self._lock:
            rows = self._read_manifest()
            if not rows:
                if why == "retake":
                    raise SessionError("nothing to retake")
                return None
            last = rows[-1]
            idx = int(last["index"])
            if only_index is not None and idx != only_index:
                return None
            for col in ("rgb_file", "thermal_temp_file", "thermal_raw_file", "thermal_color_file",
                        "thermal_tiff_file", "thermal_csv_file", "env_file"):
                if last.get(col):
                    try:
                        (self.path / last[col]).unlink()
                    except OSError:
                        pass
            self._write_manifest(rows[:-1])
            self._drop_csv_rows(self.path / "timestamp.csv", lambda r: r.get("index") == str(idx))
            self._next_index = idx
            try:
                self._prev_cap_ts = float(rows[-2]["unix_ts"]) if len(rows) > 1 else None
            except (KeyError, ValueError):
                self._prev_cap_ts = None
            self.state["captures"] = max(0, int(self.state.get("captures", 0)) - 1)
            if last.get("missing"):
                self.state["partial_captures"] = max(0, int(self.state.get("partial_captures", 0)) - 1)
            self.event(f"capture #{idx} deleted for {why}")
        return idx

    # ------------------------------------------------------------- main loop
    def _run_safe(self) -> None:
        try:
            if self.cfg["mode"] == "stream":
                self._run_stream()
            else:
                self._run_captures()
        except Exception as e:  # last line of defence: mark failed + mail
            log.exception("session %s crashed", self.id)
            self.event(f"session crashed: {e}", "error")
            if self.state.get("status") not in ("stopped", "completed"):
                self._set(status="failed", ended_at=now_iso(), end_reason=f"error: {e}")
                self.mgr.session_mail(self, "failed", f"Session crashed: {e}\nRestart it from the web UI "
                                      "(it keeps all data captured so far).", level="error")
        finally:
            self.save()

    def _stop_reason(self) -> str | None:
        st = self.cfg["stop"]
        started = parse_iso(self.state.get("started_at"))
        if st["type"] == "duration" and started:
            active = float(self.state.get("active_s", 0))
            if active >= float(st["duration_min"]) * 60:
                return f"duration {st['duration_min']} min reached"
        if st["type"] == "count" and int(self.state.get("captures", 0)) >= int(st["count"]):
            return f"{st['count']} captures reached"
        if st["type"] == "until":
            until = parse_iso(st.get("until"))
            if until and time.time() >= until:
                return f"end time {st['until']} reached"
        return None

    def _gate(self) -> bool:
        """Common checks before doing work. Returns False if we must wait/stop."""
        status = self.state["status"]
        if self._stop_req.is_set() or status in ("stopped", "completed", "failed"):
            return False
        if status == "scheduled":
            start = parse_iso(self.cfg.get("start_at")) or 0
            if time.time() < start:
                return False
            self._set(status="running", started_at=self.state.get("started_at") or now_iso(),
                      t0_unix=self.state.get("t0_unix") or time.time())
            self.event("scheduled start reached")
            self.mgr.session_mail(self, "started", "Scheduled session started.")
        if status == "paused":
            # auto-resume after a low-disk pause once space is back
            if self.state.get("pause_reason") == "low_disk" and self._disk_ok():
                self._set(status="running", pause_reason=None)
                self.event("disk space available again - resuming")
                self.mgr.session_mail(self, "resumed", "Disk space is available again, session resumed.")
            return False
        reason = self._stop_reason()
        if reason:
            self._halt_streams()   # flush stream files before the session reads as completed
            self._set(status="completed", ended_at=now_iso(), end_reason=reason)
            self.event(f"completed: {reason}")
            self.mgr.session_mail(self, "completed", f"Session completed: {reason}.")
            self._stop_req.set()
            return False
        if not self._disk_ok():
            free = disk_free_gb(config.DATASET_DIR)
            self._set(status="paused", pause_reason="low_disk")
            self.event(f"paused: low disk space ({free:.1f} GB free)", "warning")
            self.mgr.session_mail(self, "paused", f"Paused because only {free:.1f} GB is free. "
                                  "It resumes automatically when space is freed.", level="warning")
            return False
        in_win = _in_window(self.cfg["window"])
        if not in_win and status != "waiting":
            self._set(status="waiting", waiting_reason="outside active window")
            self.event("outside active time window - waiting")
        elif in_win and status == "waiting":
            self._set(status="running", waiting_reason=None)
            self.event("active time window started")
        return in_win

    def _disk_ok(self) -> bool:
        free = disk_free_gb(config.DATASET_DIR)
        return free < 0 or free >= float(config.settings.get("storage").get("min_free_gb", 5))

    def _tick_active(self, last: list[float]) -> None:
        """Accumulate time spent actually recording (for duration stop)."""
        now = time.monotonic()
        if self.state["status"] == "running" and last[0]:
            with self._lock:
                self.state["active_s"] = float(self.state.get("active_s", 0)) + (now - last[0])
        last[0] = now

    def _run_captures(self) -> None:
        mode = self.cfg["mode"]
        interval = float(self.cfg["interval_s"])
        last_cap = parse_iso(self.state.get("last_capture_at"))
        # captures sit on a fixed clock grid like cron: anchor + k*interval, the anchor being start_at or
        # else local midnight (5 min -> hh:00, hh:05, hh:10 ...). A scheduled start, a restart, a pause
        # or an outage never shifts the grid; missed slots are skipped, never captured twice.
        anchor = parse_iso(self.cfg.get("start_at")) or datetime.now().replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp()
        if last_cap and mode != "snapshot":
            next_due = next_slot(anchor, interval, last_cap + 1e-3)
        else:
            next_due = next_slot(anchor, interval, time.time())
        # the shutter calibration (a few seconds) runs just before the slot, so the capture is on time
        lead = 6.0 if (mode == "interval" and interval >= 15 and self.cfg["sources"].get("thermal")
                       and self.cfg.get("thermal_shutter_before")) else 0.0
        pre_done = None
        retry = None   # a slot whose capture failed or missed a source, re-done once the devices are back
        active_clock = [0.0]
        burst_id = int(self.state.get("bursts", 0))
        while not self._stop_req.is_set():
            self._tick_active(active_clock)
            ok = self._gate()
            self.save(force=False)
            if self._stop_req.is_set():
                break
            # manual triggers are honoured even outside the active time window
            can_manual = ok or self.state["status"] == "waiting"
            with self._lock:
                manual = self._manual.pop(0) if self._manual and can_manual else None
            if manual:
                self._capture_set(trigger=manual)
                continue
            if (lead and not ok and self.state["status"] == "scheduled" and pre_done != next_due
                    and next_due - lead <= time.time() < next_due):
                self._notes = {}
                self._shutter_before()      # calibrate before the very first slot too
                pre_done = next_due
                continue
            if not ok or mode == "snapshot":
                start = parse_iso(self.cfg.get("start_at")) if self.state["status"] == "scheduled" else None
                self._wake.wait(max(0.01, min(0.5, start - time.time())) if start else 0.5)
                self._wake.clear()
                continue
            now = time.time()
            if now < next_due:
                with self._lock:
                    self.state["next_capture_at"] = now_iso(next_due)
                if retry and self._retry_slot(retry, next_due - lead - 3):
                    retry = None
                    continue
                if lead and pre_done != next_due and now >= next_due - lead:
                    self._notes = {}
                    self._shutter_before()
                    pre_done = next_due
                    continue
                self._wake.wait(min(0.5, next_due - now))
                self._wake.clear()
                continue
            late = now - next_due
            if interval > 0 and late > min(60.0, max(2.0, interval / 2)):
                # this slot is long gone (service restarted, paused, device busy): wait for the next one
                nxt = next_slot(anchor, interval, now)
                missed = int(round((nxt - next_due) / interval))
                if late > 10.0 and missed > 0:
                    self.event(f"{missed} scheduled capture(s) were missed (paused, restarted or busy); "
                               f"next capture at the planned time {now_iso(nxt)}", "warning")
                next_due = nxt
                with self._lock:
                    self.state["next_capture_at"] = now_iso(next_due)
                continue
            if mode == "interval":
                res = self._capture_set(trigger="interval", pre_calibrated=pre_done == next_due)
                retry = None
                if res is None or res[1]:
                    retry = {"slot": next_due, "idx": res[0] if res else None,
                             "missing": res[1] if res else [s for s in GRAB_ORDER if self.cfg["sources"].get(s)],
                             "after": time.time() + 10}
            else:  # burst
                burst_id += 1
                gap = self.cfg["burst_gap_ms"] / 1000.0
                t0 = time.time()
                for k in range(self.cfg["burst_count"]):
                    if self._stop_req.is_set() or self.state["status"] != "running":
                        break
                    target = t0 + k * gap
                    if target > time.time():
                        time.sleep(target - time.time())
                    self._capture_set(trigger="burst", burst=(burst_id, k + 1))
                with self._lock:
                    self.state["bursts"] = burst_id
                if interval <= 0:
                    self._set(status="completed", ended_at=now_iso(), end_reason="single burst done")
                    self.event("completed: single burst done")
                    self.mgr.session_mail(self, "completed", "Single burst captured.")
                    break
            # schedule from the planned time (no drift); late slots are skipped at the top of the loop
            next_due += interval
            with self._lock:
                self.state["next_capture_at"] = now_iso(next_due)

    # ---------------------------------------------------------------- capture
    def _grab(self, src: str, t_req: float) -> Any:
        w = self.dev[src]
        tol = self.cfg["sync_tolerance_ms"] / 1000.0
        if src == "thermal":
            return self._grab_thermal(w, t_req, tol)
        if src == "env":
            interval = float(config.settings.get("env").get("poll_interval_s", 2))
            return w.latest(max_age=max(10.0, 3 * interval))
        s = w.wait_after(t_req, timeout=max(1.0, tol + 0.5))
        if s is None:
            s = w.latest(max_age=tol)  # accept a slightly older frame within tolerance
        return s

    def _grab_thermal(self, w, t_req: float, tol: float) -> Any:
        """Thermal frame honoring the calibration policy (the image freezes during a shutter)."""
        pol = self.cfg.get("thermal_cal_policy", "wait")
        if getattr(w, "calibrating", False) or (getattr(w, "last_cal_end", 0) or 0) > t_req - 0.05:
            if pol == "skip":
                self._notes["thermal"] = "skipped: camera calibrating"
                return None
            if pol == "use_last":
                s = w.latest(max_age=30)
                if s is not None:
                    self._notes["thermal"] = "calibrating: last frame before calibration"
                return s
            s = self._wait_settled(w, self.cfg.get("thermal_cal_wait_s", 10))
            if s is not None:
                self._notes["thermal"] = f"waited for calibration ({time.time() - t_req:.1f}s)"
                return s
        s = w.wait_after(t_req, timeout=max(1.0, tol + 0.5))
        if s is None and not getattr(w, "calibrating", False):
            s = w.latest(max_age=tol)
        return s

    def _wait_settled(self, w, max_wait: float):
        """Wait until calibration is over and the temporal average is full again."""
        deadline = time.time() + float(max_wait)
        while getattr(w, "calibrating", False) and time.time() < deadline and not self._stop_req.is_set():
            time.sleep(0.05)
        if getattr(w, "calibrating", False):
            return None
        need = max(1, int(config.settings.get("thermal").get("avg_frames", 4)))
        end = getattr(w, "last_cal_end", 0) or time.time()
        s, n = None, 0
        while n < need and time.time() < deadline:
            s = w.wait_after(end if s is None else s.ts, timeout=max(0.2, deadline - time.time()))
            if s is None:
                break
            n += 1
        return s

    def _shutter_before(self) -> None:
        w = self.dev["thermal"]
        if w.state != "online":
            return
        n0 = getattr(w, "cal_count", 0)
        w.request_action("shutter")
        deadline = time.time() + 15
        while getattr(w, "cal_count", 0) == n0 and time.time() < deadline and not self._stop_req.is_set():
            time.sleep(0.05)
        if getattr(w, "cal_count", 0) != n0:
            self._wait_settled(w, 5)
            self._notes["thermal"] = "shutter calibrated before capture"
        else:
            self.event("shutter before capture timed out", "warning")

    def _retry_slot(self, retry: dict, deadline: float) -> bool:
        """Capture a failed / partial slot again as soon as its missing devices are online, while
        there is still time before the next slot. Returns True when the retry is finished (or given up)."""
        now = time.time()
        if now > deadline:
            self.event(f"slot {now_iso(retry['slot'])[11:19]}: devices did not come back before the next "
                       f"slot, keeping the capture without {', '.join(retry['missing'])}", "warning")
            return True
        if now < retry["after"] or any(self.dev[s].state != "online" for s in retry["missing"]):
            return False
        if retry["idx"] is not None and self._drop_last("retry", only_index=retry["idx"]) is None:
            return True                      # something else was captured meanwhile: leave it
        self._notes = {"retry": f"retry of slot {now_iso(retry['slot'])[11:19]} "
                                f"(first attempt missing {', '.join(retry['missing'])})"}
        res = self._capture_set(trigger="retry", keep_notes=True)
        self.event(f"slot {now_iso(retry['slot'])[11:19]} captured again after "
                   f"{', '.join(retry['missing'])} came back" + (f" (still missing {', '.join(res[1])})" if res and res[1] else ""))
        if res is None or res[1]:
            retry.update(idx=res[0] if res else None, missing=res[1] if res else retry["missing"], after=time.time() + 20)
            return False
        return True

    def _wait_devices(self, srcs: list[str]) -> None:
        """Right after the service (re)started, devices are still connecting: give them up to 90 s
        (and at most a third of the interval) instead of saving the first capture without them."""
        if time.monotonic() - _SERVICE_T0 > 180:
            return
        limit = min(90.0, max(0.0, float(self.cfg.get("interval_s") or 0) / 3))
        deadline = time.time() + limit
        t0 = time.time()
        while time.time() < deadline and not self._stop_req.is_set():
            pending = [s for s in srcs if self.dev[s].state == "connecting"]
            if not pending:
                break
            time.sleep(0.2)
        if time.time() - t0 > 1:
            self.event(f"waited {time.time() - t0:.0f} s for devices to come online after a restart")

    def _capture_set(self, trigger: str, burst: tuple[int, int] | None = None, pre_calibrated: bool = False,
                     keep_notes: bool = False) -> tuple[int, list[str]] | None:
        """Capture one set. Returns (index, missing sources), or None when nothing was saved."""
        srcs = [s for s in GRAB_ORDER if self.cfg["sources"].get(s)]
        retries = max(0, int(self.cfg.get("retries", 3)))
        got: dict[str, Any] = {}
        # the shutter may already have run a few seconds before this slot (its note is kept)
        self._notes = {k: v for k, v in getattr(self, "_notes", {}).items() if pre_calibrated or keep_notes}
        self._wait_devices(srcs)
        if pre_calibrated:
            pass
        elif "thermal" in srcs and self.cfg.get("thermal_shutter_before") and (not burst or burst[1] == 1):
            self._shutter_before()
        # the capture's unified time: RGB + env are taken right now, thermal may come a few seconds
        # later (shutter calibration) but keeps this time in its file name and in timestamp.csv
        t_cap = time.time()
        t_req = t_cap
        for attempt in range(retries + 1):
            for src in srcs:
                if src not in got:
                    s = self._grab(src, t_req)
                    if s is not None:
                        got[src] = s
            if len(got) == len(srcs) or trigger == "burst":
                break
            if "thermal" not in got and self._notes.get("thermal", "").startswith("skipped"):
                break
            time.sleep(0.5)
            t_req = time.time()
        missing = [s for s in srcs if s not in got]
        for src in srcs:
            self._track_missing(src, src in missing)
        if missing and self.cfg.get("require_all"):
            with self._lock:
                self.state["failed_captures"] = int(self.state.get("failed_captures", 0)) + 1
            self.event(f"capture skipped: missing {', '.join(missing)} (require_all)", "warning")
            return None
        if not got:
            with self._lock:
                self.state["failed_captures"] = int(self.state.get("failed_captures", 0)) + 1
            self.event("capture failed: no source delivered data", "warning")
            return None
        with self._lock:
            idx = self._next_index
            self._next_index += 1
        row = self._write_capture(idx, got, t_cap, trigger, burst, missing)
        with self._lock:
            self.state["captures"] = int(self.state.get("captures", 0)) + 1
            self.state["last_capture_at"] = row["timestamp"]
            self.state["last_index"] = idx
            if missing:
                self.state["partial_captures"] = int(self.state.get("partial_captures", 0)) + 1
        self.save(force=True)
        return idx, missing

    def _write_capture(self, idx: int, got: dict, t_req: float, trigger: str,
                       burst: tuple[int, int] | None, missing: list[str]) -> dict:
        # every file of one capture shares the stem "<index>_<YYYY-mm-dd_HH-MM-SS.mmm>" (the unified
        # capture time t_req) and sits in a per-day folder, so names alone sort and group the data in time
        day = day_folder(t_req)
        stem = f"{idx:06d}_{file_stamp(t_req)}"
        label = self.cfg.get("label", "")
        row: dict[str, Any] = {c: "" for c in MANIFEST_COLS}
        row.update(index=idx, trigger=trigger, label=label, missing=";".join(missing),
                   **self.time_cols(t_req, self._prev_cap_ts))
        self._prev_cap_ts = t_req
        if burst:
            row["burst_id"], row["burst_pos"] = burst
        desc = f"{self.cfg.get('name', '')} #{idx} {label}".strip()
        if "rgb" in got:
            s = got["rgb"]
            ext = self.cfg["rgb_format"]
            params = [cv2.IMWRITE_JPEG_QUALITY, self.cfg["jpg_quality"]] if ext == "jpg" else [cv2.IMWRITE_PNG_COMPRESSION, 3]
            ok, buf = cv2.imencode("." + ext, s.data["image"], params)
            if ok:
                data = buf.tobytes()
                data = jpeg_add_exif(data, s.ts, desc) if ext == "jpg" else \
                    png_add_text(data, png_time_meta(s.ts, {"Description": desc}))
                rel = f"rgb/{day}/{stem}.{ext}"
                atomic_write_bytes(self.path / rel, data, fsync=False)
                row.update(rgb_file=rel, rgb_ts=now_iso(s.ts), rgb_skew_ms=round((s.ts - t_req) * 1000))
        if "thermal" in got:
            s = got["thermal"]
            ts_cfg = self.cfg["thermal_save"]
            if ts_cfg.get("temp_npy", True):
                rel = f"thermal/{day}/{stem}_temp.npy"
                atomic_write_bytes(self.path / rel, _npy_bytes(s.data["temp"].astype(np.float32)), fsync=False)
                row["thermal_temp_file"] = rel
            if ts_cfg.get("raw_npy", True):
                rel = f"thermal/{day}/{stem}_raw.npy"
                atomic_write_bytes(self.path / rel, _npy_bytes(s.data["y16"].astype(np.uint16)), fsync=False)
                row["thermal_raw_file"] = rel
            m = s.data["meta"]
            if ts_cfg.get("color_png", True):
                ok, buf = cv2.imencode(".png", thermal_png_image(s.data, s.ts, ts_cfg))
                if ok:
                    rel = f"thermal/{day}/{stem}_color.png"
                    meta = png_time_meta(s.ts, {"Description": desc,
                                                "ColorRange": f"{m.get('color_min_c')}..{m.get('color_max_c')} C"})
                    atomic_write_bytes(self.path / rel, png_add_text(buf.tobytes(), meta), fsync=False)
                    row["thermal_color_file"] = rel
            if ts_cfg.get("tiff"):
                rel = f"thermal/{day}/{stem}_temp.tif"
                atomic_write_bytes(self.path / rel, radiometric_tiff(s.data["temp"], s.ts, m, desc), fsync=False)
                row["thermal_tiff_file"] = rel
            if ts_cfg.get("csv"):
                rel = f"thermal/{day}/{stem}_temp.csv"
                b = io.StringIO()
                np.savetxt(b, s.data["temp"], fmt="%.2f", delimiter=",")
                atomic_write_bytes(self.path / rel, b.getvalue().encode(), fsync=False)
                row["thermal_csv_file"] = rel
            r = m.get("roi") or {}
            row.update(thermal_ts=now_iso(s.ts), thermal_skew_ms=round((s.ts - t_req) * 1000),
                       thermal_min_c=m["min_c"], thermal_max_c=m["max_c"], thermal_mean_c=m["mean_c"],
                       thermal_center_c=m["center_c"], thermal_fpa_c=m["fpa_c"],
                       thermal_roi_mean_c=r.get("mean_c", ""), thermal_roi_min_c=r.get("min_c", ""),
                       thermal_roi_max_c=r.get("max_c", ""),
                       thermal_probes_c=";".join(str(v) for v in m.get("probes_c") or []),
                       thermal_ambient_c=m.get("ambient_c", ""), thermal_emissivity=m.get("emissivity", ""),
                       thermal_since_cal_s=_fmt(m.get("since_cal_s")))
        note = "; ".join(n for n in (self._notes.get("thermal"), self._notes.get("retry")) if n)
        if note:
            row["thermal_note"] = note
        if "env" in got:
            s = got["env"]
            rel = f"env/{day}/{stem}.json"
            atomic_write_bytes(self.path / rel, json.dumps(env_record(idx, t_req, s), indent=1).encode(), fsync=False)
            row.update(env_file=rel, env_ts=now_iso(s.ts), env_temperature_c=_fmt(s.data.get("temperature_c")),
                       env_humidity_pct=_fmt(s.data.get("humidity_pct")))
        self._append_csv(self.path / "manifest.csv", MANIFEST_COLS, row)
        self._append_csv(self.path / "timestamp.csv", TS_COLS, timestamp_row(row, got, t_req))
        return row

    def _track_missing(self, src: str, missing: bool) -> None:
        if missing:
            self._missing_streak[src] += 1
            if self._missing_streak[src] == 3:
                w = self.dev[src]
                self.event(f"{src} missing in 3 consecutive captures (state={w.state}, error={w.last_error})", "warning")
                self.mgr.session_mail(self, f"missing-{src}",
                                      f"Source '{src}' delivered no data for 3 consecutive captures.\n"
                                      f"Device state: {w.state}\nLast error: {w.last_error or '-'}\n"
                                      "Capturing continues; the device is being reconnected automatically.",
                                      level="warning")
        else:
            if self._missing_streak[src] >= 3:
                self.event(f"{src} delivering data again")
                notifier.clear_key(f"session-{self.id}-missing-{src}")
            self._missing_streak[src] = 0

    # ---------------------------------------------------------------- stream
    def _run_stream(self) -> None:
        active_clock = [0.0]
        self._recorders.clear()
        try:
            while not self._stop_req.is_set():
                self._tick_active(active_clock)
                ok = self._gate() and self.state["status"] == "running"
                self.save(force=False)
                if ok and not self._recorders:
                    for src in ("rgb", "thermal"):
                        if self.cfg["sources"].get(src):
                            self._recorders[src] = _StreamWriter(self, src)
                            self._recorders[src].start()
                    self.event("stream recording started")
                elif not ok and self._recorders:
                    for r in self._recorders.values():
                        r.stop()
                    self._recorders.clear()
                    self.event("stream recording halted")
                if self._recorders:
                    with self._lock:
                        self.state["stream_frames"] = {k: r.frames for k, r in self._recorders.items()}
                        self.state["captures"] = sum(r.frames for r in self._recorders.values())
                self._wake.wait(0.5)
                self._wake.clear()
        finally:
            self._halt_streams()

    def _halt_streams(self) -> None:
        for r in self._recorders.values():
            r.stop()
        with self._lock:
            if self._recorders:
                self.state["stream_frames"] = {k: r.frames for k, r in self._recorders.items()}
                self.state["captures"] = sum(r.frames for r in self._recorders.values())
        self._recorders.clear()

    # ------------------------------------------------------------ env logger
    def _env_logger(self) -> None:
        """Continuous temperature/humidity log for the whole session (all modes)."""
        w = self.dev["env"]
        seq = 0
        last_write = 0.0
        env_csv = self.path / "env.csv"
        n_rows = _count_rows(env_csv)
        while not self._stop_req.is_set():
            s = w.wait_new(seq, timeout=1.0)
            if s is None:
                continue
            seq = s.seq
            if self.state.get("status") != "running":
                continue
            every = float(self.cfg.get("env_log_interval_s") or 0)
            if every and s.ts - last_write < every:
                continue
            last_write = s.ts
            row = self.time_cols(s.ts)
            row.update(temperature_c=_fmt(s.data.get("temperature_c")), humidity_pct=_fmt(s.data.get("humidity_pct")))
            self._append_csv(env_csv, ENV_COLS, row)
            n_rows += 1
            self._stream_ref["env"] = (s.ts, f"env.csv#{n_rows}")   # data row number (header = row 0)

    # ------------------------------------------------------------------ csv
    def _append_csv(self, path: Path, cols: list[str], row: dict) -> None:
        with self._lock:
            new = not path.exists() or path.stat().st_size == 0
            if not new:   # older sessions may have another column set: keep the file's header
                if path not in self._csv_headers:
                    with open(path, newline="", encoding="utf-8") as f:
                        self._csv_headers[path] = next(csv.reader(f), cols)
                cols = self._csv_headers[path]
            with open(path, "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
                if new:
                    w.writeheader()
                w.writerow(row)
                f.flush()
                os.fsync(f.fileno())
            if new:
                own(path)

    def _drop_csv_rows(self, path: Path, drop) -> None:
        """Rewrite a small CSV without the rows where drop(row) is true (retake)."""
        if not path.exists():
            return
        with open(path, newline="", encoding="utf-8") as f:
            rd = csv.DictReader(f)
            cols, rows = rd.fieldnames or TS_COLS, [r for r in rd if not drop(r)]
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore", lineterminator="\r\n")
        w.writeheader()
        w.writerows(rows)
        self._csv_headers.pop(path, None)
        atomic_write_bytes(path, buf.getvalue().encode("utf-8"))

    def _read_manifest(self) -> list[dict]:
        p = self.path / "manifest.csv"
        if not p.exists():
            return []
        with open(p, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def _write_manifest(self, rows: list[dict]) -> None:
        buf = io.StringIO()
        cols = list(rows[0].keys()) if rows else MANIFEST_COLS
        self._csv_headers.pop(self.path / "manifest.csv", None)
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore", lineterminator="\r\n")
        w.writeheader()
        w.writerows(rows)
        atomic_write_bytes(self.path / "manifest.csv", buf.getvalue().encode("utf-8"))

    # ---------------------------------------------------------------- views
    def summary(self) -> dict:
        with self._lock:
            st = dict(self.state)
        st.pop("recent_events", None)
        return {"id": self.id, "name": self.cfg.get("name"), "label": self.cfg.get("label"),
                "mode": self.cfg["mode"], "sources": self.cfg["sources"], "start_at": self.cfg.get("start_at"),
                "state": st}

    def detail(self) -> dict:
        with self._lock:
            return {"id": self.id, "config": self.cfg, "state": dict(self.state)}


class _StreamWriter:
    """Continuous recorder for one source (rgb or thermal) in stream mode.

    Layout (all names carry the local time of their first frame):
      stream/rgb/<day>/<HH>/<frame>_<stamp>.jpg            (jpg mode)
      stream/rgb/<day>/seg_<n>_<stamp>_rgb.mkv             (video mode)
      stream/thermal/<day>/chunk_<n>_<stamp>.npz           ts[], temp[N,H,W] °C, raw[N,H,W] Y16
      stream/thermal/<day>/seg_<n>_<stamp>_thermal_color.mkv
      stream/<src>_frames.csv                              one row per frame with its exact time
      timestamp.csv                                        one row per frame of the primary source (rgb, else
                                                           thermal): "file#position" of the rgb frame, of the
                                                           newest thermal frame and of the env.csv row
    """

    def __init__(self, sess: Session, src: str) -> None:
        self.s = sess
        self.src = src
        self.cfg = sess.cfg
        self.dir = mkdirs(sess.path / "stream" / src)
        self.fps = float(self.cfg["stream_fps"].get(src, 10) or 10)
        self.frames = int(sess.state.get("stream_frames", {}).get(src, 0))
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run_safe, name=f"stream-{src}-{sess.id}", daemon=True)
        self._video: cv2.VideoWriter | None = None
        self._seg_start = 0.0
        self._seg_day = ""
        self._seg_no = _max_num(self.dir, r"seg_(\d+)") + 1
        self._chunk_no = _max_num(self.dir, r"chunk_(\d+)")
        self._seg_frame = 0
        self._chunk: list[tuple[float, np.ndarray, np.ndarray]] = []
        self._chunk_start = 0.0
        self._logs: dict[str, _CsvLog] = {}
        self._prev_ts: float | None = None
        self._chunk_rel = ""
        # the primary source drives timestamp.csv (one row per frame); the others are referenced
        self.primary = src == "rgb" or not self.cfg["sources"].get("rgb")

    def start(self) -> None:
        self._t.start()

    def stop(self) -> None:
        self._stop.set()
        self._t.join(10)

    def _run_safe(self) -> None:
        try:
            self._run()
        except Exception as e:  # report and let the session loop restart us
            log.exception("stream writer %s failed", self.src)
            self.s.event(f"stream writer {self.src} error: {e}", "error")
        finally:
            self._close_segment()
            self._flush_chunk()
            for lg in self._logs.values():
                lg.close()
            self._logs.clear()

    def _run(self) -> None:
        w = self.s.dev[self.src]
        seq = 0
        period = 1.0 / self.fps
        next_t = 0.0
        miss_since = None
        while not self._stop.is_set():
            smp = w.wait_new(seq, timeout=1.0)
            if smp is None:
                miss_since = miss_since or time.time()
                if time.time() - miss_since > 5:
                    self._close_segment()   # don't leave a long gap inside one video segment
                    self._flush_chunk()
                continue
            if miss_since and time.time() - miss_since > 5:
                self.s.event(f"stream {self.src}: data resumed after {time.time() - miss_since:.0f}s gap")
            miss_since = None
            seq = smp.seq
            if smp.ts < next_t:
                continue
            next_t = max(next_t + period, smp.ts - period / 2) if next_t else smp.ts + period
            self.frames += 1
            if self.src == "rgb":
                self._write_rgb(smp)
            else:
                self._write_thermal(smp)

    # --- rgb: jpg per frame or segmented video
    def _write_rgb(self, smp) -> None:
        img = smp.data["image"]
        if self.cfg["stream_rgb_format"] == "video":
            self._frame_done(smp.ts, self._video_frame(img, smp.ts, "rgb", self.frames))
            return
        hour = time.strftime("%H", time.localtime(smp.ts))
        rel = f"stream/rgb/{day_folder(smp.ts)}/{hour}/{self.frames:07d}_{file_stamp(smp.ts)}.jpg"
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, self.cfg["jpg_quality"]])
        if ok:
            atomic_write_bytes(self.s.path / rel, jpeg_add_exif(buf.tobytes(), smp.ts), fsync=False)
            self._index_row("rgb_frames.csv", smp.ts, rel, "", self.frames)
            self._frame_done(smp.ts, rel)

    def _frame_done(self, ts: float, ref: str) -> None:
        self.s._stream_ref[self.src] = (ts, ref)
        if self.primary:
            self._timestamp_row(ts)

    def _timestamp_row(self, ts: float) -> None:
        """Pair this frame with the newest frame of the other camera and the newest env reading."""
        s, cfg = self.s, self.cfg
        row: dict[str, Any] = {c: "" for c in TS_COLS}
        row.update(index=self.frames, timestamp=now_iso(ts), unix_ts=f"{ts:.3f}")
        missing, notes = [], []
        for src in ("rgb", "thermal"):
            if not cfg["sources"].get(src):
                continue
            ref = s._stream_ref.get(src)
            tol = 0.001 if src == self.src else max(1.0, 2.5 / float(cfg["stream_fps"].get(src) or 1))
            if ref and abs(ref[0] - ts) <= tol:
                row[src], row[f"{src}_offset_s"] = ref[1], _off(ref[0], ts)
            else:
                missing.append(src)
                if src == "thermal" and getattr(s.dev["thermal"], "calibrating", False):
                    notes.append("thermal calibrating")
        if cfg["sources"].get("env"):
            e = s._stream_ref.get("env")
            poll = float(config.settings.get("env").get("poll_interval_s", 2))
            if e and abs(ts - e[0]) <= max(10.0, 3 * poll):
                row["env"], row["env_offset_s"] = e[1], _off(e[0], ts)
            else:
                missing.append("env")
        row["missing"], row["note"] = ";".join(missing), "; ".join(notes)
        self._log("timestamp.csv", s.path / "timestamp.csv", TS_COLS).write(row)

    def _video_frame(self, img: np.ndarray, ts: float, kind: str, frame_no: int) -> str:
        day = day_folder(ts)
        if self._video is not None and (time.time() - self._seg_start >= float(self.cfg["segment_s"])
                                        or day != self._seg_day):
            self._close_segment()
        if self._video is None:
            h, w = img.shape[:2]
            sub = mkdirs(self.dir / day)
            name = f"seg_{self._seg_no:04d}_{file_stamp(ts)}_{kind}.mkv"
            self._video_path = sub / name
            vw = cv2.VideoWriter(str(self._video_path), cv2.VideoWriter_fourcc(*"MJPG"), self.fps, (w, h))
            if not vw.isOpened():
                raise RuntimeError(f"cannot open video writer {name}")
            self._video, self._seg_start, self._seg_frame, self._seg_day = vw, time.time(), 0, day
            self._video_rel = f"stream/{self.src}/{day}/{name}"
        self._video.write(img)
        csv_name = "rgb_frames.csv" if self.src == "rgb" else "thermal_color_video.csv"
        self._index_row(csv_name, ts, self._video_rel, str(self._seg_frame), frame_no)
        ref = f"{self._video_rel}#{self._seg_frame}"
        self._seg_frame += 1
        return ref

    def _close_segment(self) -> None:
        if self._video is not None:
            self._video.release()
            own(self._video_path)
            self._video = None
            self._seg_no += 1

    # --- thermal: compressed npz chunks (temperature + raw) + optional color video
    def _write_thermal(self, smp) -> None:
        if self._chunk and day_folder(self._chunk[0][0]) != day_folder(smp.ts):
            self._flush_chunk()          # chunks never cross midnight
        if not self._chunk:
            self._chunk_start = time.time()
            self._chunk_no += 1
            self._chunk_rel = (f"stream/thermal/{day_folder(smp.ts)}/"
                               f"chunk_{self._chunk_no:06d}_{file_stamp(smp.ts)}.npz")
        self._chunk.append((smp.ts, smp.data["temp"], smp.data["y16"], self.frames))
        if self.cfg.get("stream_thermal_color_video", True):
            color = cv2.resize(smp.data["color"], None, fx=4, fy=4, interpolation=cv2.INTER_NEAREST)
            self._video_frame(color, smp.ts, "thermal_color", self.frames)
        self._frame_done(smp.ts, f"{self._chunk_rel}#{len(self._chunk) - 1}")
        if time.time() - self._chunk_start >= 10 or len(self._chunk) >= 300:
            self._flush_chunk()

    def _flush_chunk(self) -> None:
        if not self._chunk:
            return
        chunk, self._chunk = self._chunk, []
        rel = self._chunk_rel
        buf = io.BytesIO()
        np.savez_compressed(buf, ts=np.array([c[0] for c in chunk], np.float64),
                            frame=np.array([c[3] for c in chunk], np.int64),
                            temp=np.stack([c[1] for c in chunk]).astype(np.float32),
                            raw=np.stack([c[2] for c in chunk]).astype(np.uint16))
        atomic_write_bytes(self.s.path / rel, buf.getvalue())
        for i, c in enumerate(chunk):
            self._index_row("thermal_frames.csv", c[0], rel, str(i), c[3])

    def _log(self, name: str, path: Path, cols: list[str]) -> "_CsvLog":
        lg = self._logs.get(name)
        if lg is None:
            lg = self._logs[name] = _CsvLog(path, cols)
        return lg

    def _index_row(self, name: str, ts: float, file: str, pos: str, frame_no: int) -> None:
        row = self.s.time_cols(ts)
        row.update(frame=frame_no, file=file, frame_in_file=pos)
        self._log(name, self.s.path / "stream" / name, STREAM_COLS).write(row)


def _count_rows(path: Path) -> int:
    """Data rows of a CSV (header excluded)."""
    try:
        with open(path, newline="", encoding="utf-8") as f:
            return max(0, sum(1 for _ in csv.reader(f)) - 1)
    except OSError:
        return 0


def _max_num(root: Path, pattern: str) -> int:
    rx = re.compile(pattern)
    hi = 0
    for _r, _d, files in os.walk(root):
        for fn in files:
            m = rx.match(fn)
            if m:
                hi = max(hi, int(m.group(1)))
    return hi


class _CsvLog:
    """Append-only CSV kept open; flushed every second, fsynced every 5 s and on close.

    Used for per-frame stream indices, where an fsync per row would cap the FPS.
    """

    def __init__(self, path: Path, cols: list[str]) -> None:
        new = not path.exists() or path.stat().st_size == 0
        if not new:   # resuming: keep the existing header
            with open(path, newline="", encoding="utf-8") as f:
                cols = next(csv.reader(f), cols)
        self.f = open(path, "a", newline="", encoding="utf-8")
        if new:
            own(path)
        self.w = csv.DictWriter(self.f, fieldnames=cols, extrasaction="ignore")
        if new:
            self.w.writeheader()
        self._flush_t = self._sync_t = time.monotonic()

    def write(self, row: dict) -> None:
        self.w.writerow(row)
        now = time.monotonic()
        if now - self._flush_t >= 1.0:
            self.f.flush()
            self._flush_t = now
            if now - self._sync_t >= 5.0:
                os.fsync(self.f.fileno())
                self._sync_t = now

    def close(self) -> None:
        try:
            self.f.flush()
            os.fsync(self.f.fileno())
        finally:
            self.f.close()


def _npy_bytes(arr: np.ndarray) -> bytes:
    b = io.BytesIO()
    np.save(b, arr)
    return b.getvalue()


def _fmt(v) -> str:
    return "" if v is None else f"{v:.1f}"


def _off(ts: float | None, t0: float) -> str:
    return "" if ts is None else f"{ts - t0:.3f}"


def env_record(idx: int, t_cap: float, s) -> dict:
    """Per-capture env file: the reading used for this capture and how old it was."""
    return {"index": idx, "timestamp": now_iso(t_cap), "unix_ts": round(t_cap, 3),
            "temperature_c": s.data.get("temperature_c"), "humidity_pct": s.data.get("humidity_pct"),
            "sensor": "TH10S", "sensor_timestamp": now_iso(s.ts), "sensor_unix_ts": round(s.ts, 3),
            "offset_s": round(s.ts - t_cap, 3)}


def thermal_primary(row: dict) -> str:
    """The thermal file timestamp.csv points to: °C data first, the color image last."""
    return next((row[c] for c in THERMAL_PRIMARY if row.get(c)), "")


def timestamp_row(row: dict, got: dict, t_cap: float) -> dict:
    g = lambda k: got[k].ts if k in got else None  # noqa: E731
    return {"index": row["index"], "timestamp": row["timestamp"], "unix_ts": row["unix_ts"],
            "rgb": row.get("rgb_file", ""), "thermal": thermal_primary(row), "env": row.get("env_file", ""),
            "rgb_offset_s": _off(g("rgb"), t_cap), "thermal_offset_s": _off(g("thermal"), t_cap),
            "env_offset_s": _off(g("env"), t_cap), "missing": row.get("missing", ""),
            "note": row.get("thermal_note", "")}


def backfill_timestamps(sess: "Session") -> int:
    """Sessions recorded before timestamp.csv existed: build it (and the env files) from manifest.csv."""
    p = sess.path
    if sess.cfg["mode"] == "stream" or (p / "timestamp.csv").exists() or not (p / "manifest.csv").exists():
        return 0
    with open(p / "manifest.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    out = []
    for r in rows:
        try:
            t = float(r["unix_ts"])
        except (KeyError, ValueError):
            continue
        env = ""
        if r.get("env_ts"):
            env = f"env/{day_folder(t)}/{int(r['index']):06d}_{file_stamp(t)}.json"
            if not (p / env).exists():
                et = parse_iso(r["env_ts"]) or t
                rec = {"index": int(r["index"]), "timestamp": r["timestamp"], "unix_ts": round(t, 3),
                       "temperature_c": _float(r.get("env_temperature_c")), "humidity_pct": _float(r.get("env_humidity_pct")),
                       "sensor": "TH10S", "sensor_timestamp": r["env_ts"], "sensor_unix_ts": round(et, 3),
                       "offset_s": round(et - t, 3)}
                atomic_write_bytes(p / env, json.dumps(rec, indent=1).encode(), fsync=False)
        offs = {k: _off(parse_iso(r.get(f"{k}_ts")), t) if r.get(f"{k}_ts") else "" for k in SOURCES}
        out.append({"index": r["index"], "timestamp": r["timestamp"], "unix_ts": r["unix_ts"],
                    "rgb": r.get("rgb_file", ""), "thermal": thermal_primary(r), "env": env,
                    "rgb_offset_s": offs["rgb"], "thermal_offset_s": offs["thermal"], "env_offset_s": offs["env"],
                    "missing": r.get("missing", ""), "note": r.get("thermal_note", "")})
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=TS_COLS, extrasaction="ignore", lineterminator="\r\n")
    w.writeheader()
    w.writerows(out)
    atomic_write_bytes(p / "timestamp.csv", buf.getvalue().encode("utf-8"))
    return len(out)


def _float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def thermal_png_image(d: dict, ts: float, ts_cfg: dict) -> np.ndarray:
    """Saved false-color image: optional upscale and burnt-in time / temperatures / color bar."""
    img = d["color"]
    k = int(ts_cfg.get("color_scale", 1) or 1)
    if k > 1:
        interp = cv2.INTER_CUBIC if ts_cfg.get("color_smooth", True) else cv2.INTER_NEAREST
        img = cv2.resize(img, (img.shape[1] * k, img.shape[0] * k), interpolation=interp)
    if not ts_cfg.get("color_overlay"):
        return img
    img = img.copy()
    m = d.get("meta", {})
    h, w = img.shape[:2]
    fs = max(0.3, w / 600 * 0.5)
    th = max(1, int(round(fs * 2)))
    bar_w = max(6, w // 30)
    lo, hi = m.get("color_min_c"), m.get("color_max_c")
    from .vendor.uti120.palettes import apply_palette
    grad = np.linspace(255, 0, max(2, h - 40)).astype(np.uint8)[:, None].repeat(bar_w, 1)
    pal = apply_palette(grad, int(config.settings.get("thermal").get("palette", 5)))
    img[20:20 + pal.shape[0], w - bar_w - 4:w - 4] = pal

    def put(text: str, y: int, x: int = 4) -> None:
        cv2.putText(img, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, fs, (0, 0, 0), th + 2, cv2.LINE_AA)
        cv2.putText(img, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, fs, (255, 255, 255), th, cv2.LINE_AA)

    lh = int(22 * fs / 0.5)
    put(file_stamp(ts).replace("_", " "), lh)
    put(f"C {m.get('center_c')}  max {m.get('max_c')}  min {m.get('min_c')}", h - 6)
    if hi is not None:
        put(f"{hi:.1f}", lh, w - bar_w - 4 - int(70 * fs / 0.5))
        put(f"{lo:.1f}", h - 6 - lh, w - bar_w - 4 - int(70 * fs / 0.5))
    return img


def radiometric_tiff(temp: np.ndarray, ts: float, meta: dict, desc: str) -> bytes:
    """float32 TIFF where pixel = °C (opens in ImageJ/Fiji, QGIS, MATLAB). Metadata as ImageJ key=value."""
    import tifffile
    t = np.ascontiguousarray(temp, dtype=np.float32)
    lines = ["ImageJ=1.53k", "unit=C", f"min={float(t.min()):.2f}", f"max={float(t.max()):.2f}",
             f"timestamp={now_iso(ts)}", f"unix_ts={ts:.3f}", f"description={desc}"]
    for k in ("emissivity", "ambient_c", "ambient_src", "fpa_c", "lens_c", "shutter_c", "range",
              "frame_counter", "since_cal_s"):
        if meta.get(k) is not None:
            lines.append(f"{k}={meta[k]}")
    th = config.settings.get("thermal")
    lines.append("filters=" + ",".join(f"{k}:{th.get(k)}" for k in (
        "destripe", "destripe_strength", "avg_frames", "tff_std", "spatial_sigma", "flatfield", "rotate", "flip")))
    b = io.BytesIO()
    tifffile.imwrite(b, t, photometric="minisblack", description="\n".join(lines), software="fruit_collect",
                     datetime=time.strftime("%Y:%m:%d %H:%M:%S", time.localtime(ts)),
                     compression="zlib", metadata=None,
                     extratags=[(340, "f", 1, float(t.min()), True), (341, "f", 1, float(t.max()), True)])
    return b.getvalue()


def write_readme(s: "Session") -> None:
    """Human readable description of the dataset folder (time conventions first)."""
    c, st = s.cfg, s.state
    tz = st.get("timezone") or tz_info()
    srcs = ", ".join(k for k, v in c["sources"].items() if v)
    th = (st.get("settings_at_start") or {}).get("thermal", {})
    lines = [
        f"Dataset session: {s.id}",
        f"Name: {c.get('name')}    Label: {c.get('label')}",
        f"Notes: {c.get('notes')}",
        f"Mode: {c['mode']}    Sources: {srcs}",
        f"Created: {st.get('created_at')}    Started: {st.get('started_at')}",
        "",
        "TIME CONVENTIONS",
        f"  All local times are {tz.get('name')} (UTC{tz.get('utc_offset')}); every CSV also has unix_ts",
        "  (seconds since epoch, UTC) and utc (ISO, Z) so data can be aligned with any other source.",
        "  elapsed_s   = seconds since the session time origin (t0 = first start, " + str(st.get("t0_unix")) + ")",
        "  day_index   = calendar day of the session, 1 = day of t0 (useful for multi-day ripening runs)",
        "  hour_of_day = local clock hour as a decimal (17.5 = 17:30), for daily cycles",
        "  dt_prev_s   = seconds since the previous capture (gaps show device/service outages)",
        "  UNIFIED CAPTURE TIME: each capture has one time = the moment the RGB image and the",
        "  temperature/humidity reading are taken. The thermal image is taken right after, or - if the",
        "  camera is in a shutter calibration (image frozen ~3 s) - as soon as it is over, but it keeps",
        "  the capture's time. File names start with the capture index and this time:",
        "      <index>_<YYYY-mm-dd>_<HH-MM-SS.mmm>  and are grouped in per-day folders.",
        "  All files of one capture share that stem.",
        "  timestamp.csv  = the table to use: index, timestamp, unix_ts, then the path of the rgb,",
        "                  thermal and env data of that capture (relative to this folder), and",
        "                  rgb_offset_s / thermal_offset_s / env_offset_s = when each source's data was",
        "                  really taken minus the unified time (thermal > 0 after waiting for a calibration),",
        "                  missing = sources without data, note = why (calibration wait / skip).",
        "                  Stream mode: one row per frame of the primary camera; references are",
        "                  'file#n' = frame n (0-based) inside a video segment / .npz chunk, and",
        "                  'env.csv#n' = data row n (1-based) of env.csv.",
        "  Per-source exact times and their skew in ms are also in manifest.csv (rgb_ts / thermal_ts / env_ts).",
        "  JPEG files carry EXIF DateTimeOriginal + SubSecTimeOriginal + OffsetTimeOriginal,",
        "  PNG files a 'Creation Time' text chunk.",
        "",
        "FILES",
        "  timestamp.csv  unified time + rgb / thermal / env path of every capture (see above)",
        "  manifest.csv   one row per synchronized capture (snapshot / interval / burst modes), all details",
        "  env.csv        temperature (°C) / humidity (%RH) log of the TH10S for the whole session",
        "  events.log     start / stop / pause / device problems / automatic resumes",
        "  session.json   full configuration, device settings at start, counters",
        "  rgb/<day>/<stem>.jpg|png                 RGB image",
        "  thermal/<day>/<stem>_temp.npy            float32 °C, filtered (see below)",
        "  thermal/<day>/<stem>_raw.npy             uint16 raw Y16 sensor values, unfiltered",
        "  thermal/<day>/<stem>_color.png           false-color image (color range in the PNG text chunk)",
        "  thermal/<day>/<stem>_temp.tif            (optional) float32 °C radiometric TIFF, metadata in ImageDescription",
        "  thermal/<day>/<stem>_temp.csv            (optional) °C matrix as CSV",
        "  env/<day>/<stem>.json                    temperature_c / humidity_pct of the capture + sensor time",
        "  stream/...                               stream mode, see stream/*_frames.csv (one row per frame)",
        "",
        "THERMAL PROCESSING (at session start)",
        f"  emissivity={th.get('emissivity')}  reflected/ambient={th.get('ambient_mode')} "
        f"(manual value {th.get('ambient_temp')} °C; per-capture value in thermal_ambient_c)",
        f"  calibration: auto={th.get('auto_shutter')} periodic every {th.get('cal_interval')} s; capture policy "
        f"{c.get('thermal_cal_policy')}, shutter before each capture={c.get('thermal_shutter_before')}",
        "  thermal_since_cal_s = seconds since the last shutter calibration; thermal_note explains waits/skips.",
        f"  ROI={th.get('roi')}  probes={th.get('probes')} (normalised x,y in the saved orientation) ->",
        "  thermal_roi_mean_c / _min_c / _max_c and thermal_probes_c (';' separated, P1;P2;...)",
        f"  destripe={th.get('destripe')} (strength {th.get('destripe_strength')})",
        f"  temporal average={th.get('avg_frames')} frames  vendor TFF={th.get('tff_std')}  spatial sigma={th.get('spatial_sigma')}",
        f"  flat-field={th.get('flatfield')}  color={th.get('color_mode')} {th.get('color_min')}..{th.get('color_max')} °C",
        f"  rotate={th.get('rotate')} flip={th.get('flip')}",
        "",
        "Python example:",
        "  import pandas as pd, numpy as np",
        "  t = pd.read_csv('timestamp.csv', parse_dates=['timestamp'])",
        "  temp = np.load(t.thermal[0])            # 2-D array in °C (when .npy is saved)",
        "  env = pd.read_json(t.env[0], typ='series')",
    ]
    text = "\n".join(lines) + "\n"
    atomic_write_bytes(s.path / "README.txt", text.encode("utf-8"))


class Recorder:
    """Creates, lists, resumes and deletes sessions."""

    def __init__(self, devices: DeviceManager) -> None:
        self.dev = devices
        self.sessions: dict[str, Session] = {}
        self._lock = threading.Lock()
        mkdirs(config.DATASET_DIR)

    def load_existing(self) -> None:
        """Called at start-up: index old sessions and resume interrupted ones."""
        for p in sorted(config.DATASET_DIR.iterdir()):
            sj = p / "session.json"
            if not sj.is_file():
                continue
            data = read_json(sj)
            if not data or "config" not in data:
                log.warning("skipping unreadable session %s", p)
                continue
            try:
                cfg = validate_config(data["config"])
            except SessionError as e:
                log.warning("session %s has invalid config: %s", p.name, e)
                continue
            s = Session(p.name, p, cfg, data.get("state", {}), self.dev, self)
            self.sessions[s.id] = s
            try:
                n = backfill_timestamps(s)
                if n:
                    log.info("session %s: timestamp.csv built from manifest (%d rows)", s.id, n)
            except Exception:  # an old, odd manifest must not stop the service
                log.exception("timestamp.csv backfill failed for %s", s.id)
            if s.state.get("status") in RESUMABLE:
                last = s.state.get("last_capture_at") or s.state.get("started_at")
                s.event(f"service restarted - resuming session (last activity {last})", "warning")
                with s._lock:
                    s.state["resumed"] = int(s.state.get("resumed", 0)) + 1
                s.save()
                s.start_thread()
                self.session_mail(s, "resumed", "The service restarted (crash, reboot or update) and this "
                                  f"session was resumed automatically.\nLast activity before restart: {last}",
                                  level="warning")
            elif s.state.get("status") == "paused":
                s.start_thread()  # keeps the paused session controllable

    def create(self, raw: dict) -> Session:
        cfg = validate_config(raw)
        name = safe_name(cfg.get("name") or cfg.get("label") or cfg["mode"])
        sid = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{name}"
        path = config.DATASET_DIR / sid
        n = 1
        while path.exists():
            n += 1
            path = config.DATASET_DIR / f"{sid}_{n}"
        mkdirs(path)
        start_at = parse_iso(cfg.get("start_at"))
        scheduled = bool(start_at and start_at > time.time() + 1)
        state = {
            "status": "scheduled" if scheduled else "running",
            "created_at": now_iso(),
            "started_at": None if scheduled else now_iso(),
            "t0_unix": None if scheduled else time.time(),
            "timezone": tz_info(),
            "settings_at_start": {k: config.settings.get(k) for k in ("rgb", "thermal", "env")},
            "captures": 0, "failed_captures": 0, "partial_captures": 0,
            "devices_at_start": {k: {"state": v["state"], "info": v["info"]} for k, v in self.dev.status().items()},
        }
        s = Session(path.name, path, cfg, state, self.dev, self)
        s.save()
        write_readme(s)
        s.event(f"session created: mode={cfg['mode']} sources={[k for k, v in cfg['sources'].items() if v]}"
                + (f" scheduled for {cfg['start_at']}" if scheduled else ""))
        with self._lock:
            self.sessions[s.id] = s
        s.start_thread()
        if not scheduled:
            self.session_mail(s, "started", "Session started.")
        return s

    def get(self, sid: str) -> Session:
        s = self.sessions.get(sid)
        if not s:
            raise KeyError(sid)
        return s

    def restart(self, sid: str) -> Session:
        """Continue a stopped / failed / completed session in the same folder."""
        s = self.get(sid)
        if s.is_alive() and s.state["status"] in ACTIVE:
            raise SessionError("session is already active")
        s.join_threads()
        with s._lock:
            s.state.update(status="running", end_reason=None, ended_at=None)
        s.event("session restarted by user")
        s.save()
        s.start_thread()
        return s

    def delete(self, sid: str) -> None:
        s = self.get(sid)
        if s.state.get("status") in ACTIVE:
            raise SessionError("stop the session before deleting it")
        s.join_threads()
        target = s.path.resolve()
        if target.parent != config.DATASET_DIR.resolve():
            raise SessionError("refusing to delete outside the dataset folder")
        shutil.rmtree(target)
        self.sessions.pop(sid, None)

    def list(self) -> list[dict]:
        return [s.summary() for s in sorted(self.sessions.values(), key=lambda x: x.id, reverse=True)]

    def active(self) -> list[Session]:
        return [s for s in self.sessions.values() if s.state.get("status") in ACTIVE]

    def session_mail(self, s: Session, kind: str, text: str, level: str = "info") -> None:
        cat = "session" if kind in ("started", "completed", "stopped") else "session_problem"
        st = s.state
        body = (f"{text}\n\nSession: {s.id}\nName: {s.cfg.get('name')}  Label: {s.cfg.get('label')}\n"
                f"Mode: {s.cfg['mode']}  Status: {st.get('status')}\n"
                f"Captures: {st.get('captures', 0)} (partial {st.get('partial_captures', 0)}, "
                f"failed {st.get('failed_captures', 0)})\nFolder: {s.path}\n")
        notifier.notify(f"Session {s.cfg.get('name') or s.id}: {kind}", body,
                        key=f"session-{s.id}-{kind}", level=level, force=kind in ("started", "completed", "resumed"),
                        category=cat)

    def shutdown(self) -> None:
        for s in list(self.sessions.values()):
            s._stop_req.set()   # status stays 'running' on purpose -> resumed after restart
            s._wake.set()
        for s in list(self.sessions.values()):
            if s._thread:
                s._thread.join(5)
            s.save()
