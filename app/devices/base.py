"""Device worker base class.

Every device runs in its own thread:

    connect -> read loop -> (error) -> close -> back-off -> connect ...

so a device that is unplugged, crashes or times out is retried forever with
exponential back-off (1s .. 30s) without affecting the other devices or the
web server. The newest sample is kept in memory; consumers (live view,
recorder) never talk to the hardware directly.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .. import config

log = logging.getLogger(__name__)


class DeviceError(RuntimeError):
    pass


@dataclass
class Sample:
    seq: int
    ts: float                     # wall clock (time.time()) at acquisition
    data: dict[str, Any] = field(default_factory=dict)


class DeviceWorker:
    name = "device"
    #: consecutive read() calls returning None before we force a reconnect
    fail_limit = 30

    def __init__(self) -> None:
        self.state = "stopped"            # stopped|disabled|connecting|online|error
        self.last_error = ""
        self.last_error_ts = 0.0
        self.info: dict[str, Any] = {}
        self.connects = 0
        self.errors = 0
        self.online_since = 0.0
        self.down_since = time.time()     # used by the watchdog for alert grace
        self.heartbeat = time.monotonic()
        self._latest: Sample | None = None
        self._seq = 0
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._restart = threading.Event()
        self._thread: threading.Thread | None = None
        self._fps_t: list[float] = []
        self._action_lock = threading.Lock()

    # ------------------------------------------------------------ overrides
    def enabled(self) -> bool:
        return bool(config.settings.get(self.name).get("enabled", True))

    def open(self) -> None:          # raise on failure
        raise NotImplementedError

    def read(self) -> dict | None:   # one sample, or None for a transient miss
        raise NotImplementedError

    def close(self) -> None:
        pass

    # -------------------------------------------------------------- control
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=f"dev-{self.name}", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        if self._thread:
            self._thread.join(timeout)

    def request_restart(self, reason: str = "manual") -> None:
        log.info("[%s] restart requested: %s", self.name, reason)
        self._restart.set()

    # ------------------------------------------------------------ consumers
    def latest(self, max_age: float | None = None) -> Sample | None:
        s = self._latest
        if s is None:
            return None
        if max_age is not None and time.time() - s.ts > max_age:
            return None
        return s

    def wait_new(self, after_seq: int, timeout: float) -> Sample | None:
        """Block until a sample with seq > after_seq exists (or timeout)."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while not self._stop.is_set():
                s = self._latest
                if s is not None and s.seq > after_seq:
                    return s
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self._cond.wait(left)
        return None

    def wait_after(self, t_wall: float, timeout: float) -> Sample | None:
        """Block until a sample acquired at/after wall time `t_wall` exists."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while not self._stop.is_set():
                s = self._latest
                if s is not None and s.ts >= t_wall:
                    return s
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self._cond.wait(left)
        return None

    def fps(self) -> float:
        t = self._fps_t
        now = time.time()
        recent = [x for x in t if now - x < 5]
        if len(recent) < 2:
            return 0.0
        return (len(recent) - 1) / max(recent[-1] - recent[0], 1e-6)

    def status(self) -> dict:
        s = self._latest
        return {
            "name": self.name,
            "state": self.state,
            "enabled": self.enabled(),
            "last_error": self.last_error,
            "last_error_ts": self.last_error_ts,
            "connects": self.connects,
            "errors": self.errors,
            "online_since": self.online_since if self.state == "online" else None,
            "down_since": self.down_since if self.state != "online" else None,
            "last_sample_ts": s.ts if s else None,
            "last_sample_age": (time.time() - s.ts) if s else None,
            "fps": round(self.fps(), 2),
            "heartbeat_age": round(time.monotonic() - self.heartbeat, 1),
            "info": self.info,
        }

    # -------------------------------------------------------------- internal
    def _publish(self, data: dict, ts: float | None = None) -> Sample:
        with self._cond:
            self._seq += 1
            s = Sample(self._seq, ts if ts is not None else time.time(), data)
            self._latest = s
            self._cond.notify_all()
        self._fps_t.append(s.ts)
        if len(self._fps_t) > 200:
            del self._fps_t[:100]
        return s

    def _set_error(self, msg: str) -> None:
        self.last_error = msg
        self.last_error_ts = time.time()
        self.errors += 1

    def _go_down(self, state: str) -> None:
        if self.state == "online":
            self.down_since = time.time()
        self.state = state

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            self.heartbeat = time.monotonic()
            if not self.enabled():
                self._go_down("disabled")
                self._stop.wait(1.0)
                continue
            self._restart.clear()
            try:
                self.state = "connecting" if self.state != "error" else "error"
                self.open()
                self.connects += 1
                self.state = "online"
                self.online_since = time.time()
                self.last_error = ""
                backoff = 1.0
                log.info("[%s] online %s", self.name, self.info)
                misses = 0
                stale_s = float(config.settings.get("watchdog").get("stale_s", 15))
                last_ok = time.monotonic()
                while not self._stop.is_set() and not self._restart.is_set() and self.enabled():
                    self.heartbeat = time.monotonic()
                    data = self.read()
                    if data is None:
                        misses += 1
                        if misses >= self.fail_limit:
                            raise DeviceError(f"{misses} consecutive read failures")
                        if time.monotonic() - last_ok > stale_s and self.stale_check():
                            raise DeviceError(f"no data for {stale_s:.0f}s")
                        continue
                    misses = 0
                    last_ok = time.monotonic()
                    ts = data.pop("_ts", None)
                    self._publish(data, ts)
            except Exception as e:  # any driver error -> reconnect cycle
                self._set_error(f"{type(e).__name__}: {e}")
                log.warning("[%s] error: %s", self.name, self.last_error)
                self._go_down("error")
            finally:
                try:
                    self.close()
                except Exception:  # teardown of a broken device must not kill the loop
                    log.debug("[%s] close failed", self.name, exc_info=True)
            if self._stop.is_set():
                break
            if self._restart.is_set():
                self._go_down("connecting")
                self._restart.clear()
                backoff = 1.0
                continue
            if self.state == "online":   # left the loop because it was disabled
                continue
            self._wait_backoff(backoff)
            backoff = min(backoff * 2, 10.0)  # re-plugged devices come back within ~10 s
        self._go_down("stopped")
        self.close()

    def stale_check(self) -> bool:
        """Devices with slow natural rates can override to skip the stale test."""
        return True

    def _wait_backoff(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end and not self._stop.is_set() and not self._restart.is_set():
            self.heartbeat = time.monotonic()
            self._stop.wait(min(0.5, end - time.monotonic()))
