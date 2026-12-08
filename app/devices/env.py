"""TH10S-B-PE temperature / humidity sensor (RS485, Modbus RTU) worker.

From the EPCB user guide: default slave address 0x01, 9600 baud 8N1,
function 0x03 (0x04 also works), register 0x0000 = temperature (signed,
0.1 °C, 0x8000 = no data), register 0x0001 = humidity (0.1 %RH).
"""
from __future__ import annotations

import collections
import glob
import logging
import math
import re
import struct
import time

from .. import config
from .base import DeviceError, DeviceWorker

log = logging.getLogger(__name__)


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def build_read(addr: int, reg: int, count: int, func: int = 0x03) -> bytes:
    pdu = struct.pack(">BBHH", addr, func, reg, count)
    return pdu + struct.pack("<H", crc16(pdu))


def parse_read(resp: bytes, addr: int, count: int, func: int = 0x03) -> list[int]:
    n = 5 + 2 * count
    if len(resp) < n:
        raise DeviceError(f"short response ({len(resp)}/{n} bytes): {resp.hex()}")
    resp = resp[:n]
    if crc16(resp[:-2]) != struct.unpack("<H", resp[-2:])[0]:
        raise DeviceError(f"CRC mismatch: {resp.hex()}")
    if resp[0] != addr or resp[1] != func or resp[2] != 2 * count:
        raise DeviceError(f"unexpected header: {resp.hex()}")
    return list(struct.unpack(f">{count}H", resp[3:3 + 2 * count]))


def list_serial_ports() -> list[str]:
    return sorted(glob.glob("/dev/serial/by-id/*")) + sorted(glob.glob("/dev/ttyUSB*")) + sorted(glob.glob("/dev/ttyACM*"))


class EnvWorker(DeviceWorker):
    name = "env"
    fail_limit = 5

    def __init__(self) -> None:
        super().__init__()
        self.ser = None
        self.history: collections.deque = collections.deque(maxlen=50000)  # ~24 h at 2 s
        self._next = 0.0

    def stale_check(self) -> bool:
        return False  # read() itself paces to the poll interval

    def _resolve(self, cfg: dict) -> str:
        port = str(cfg.get("port") or "auto")
        if port != "auto":
            return port
        ports = list_serial_ports()
        if not ports:
            raise DeviceError("no serial port (/dev/ttyUSB*) found")
        pat = re.compile(cfg.get("match") or ".", re.I)
        for p in ports:
            if pat.search(p):
                return p
        return ports[0]

    def open(self) -> None:
        import serial
        cfg = config.settings.get("env")
        port = self._resolve(cfg)
        self.ser = serial.Serial(port, int(cfg.get("baud", 9600)), bytesize=8, parity="N",
                                 stopbits=1, timeout=0.5)
        self.info = {"port": port, "baud": int(cfg.get("baud", 9600)), "address": int(cfg.get("address", 1))}
        self._query(cfg)  # fail fast if nothing answers
        self._next = 0.0

    def _query(self, cfg: dict) -> tuple[float | None, float | None]:
        addr = int(cfg.get("address", 1))
        last = None
        for _ in range(3):
            try:
                self.ser.reset_input_buffer()
                self.ser.write(build_read(addr, 0x0000, 2))
                self.ser.flush()
                resp = self.ser.read(9)
                t_raw, h_raw = parse_read(resp, addr, 2)
                temp = None if t_raw == 0x8000 else struct.unpack(">h", struct.pack(">H", t_raw))[0] / 10.0
                hum = None if h_raw == 0x8000 else h_raw / 10.0
                return temp, hum
            except DeviceError as e:
                last = e
                time.sleep(0.2)
        raise DeviceError(f"no valid Modbus answer: {last}")

    def read(self) -> dict | None:
        cfg = config.settings.get("env")
        interval = max(0.5, float(cfg.get("poll_interval_s", 2.0)))
        while True:
            wait = self._next - time.monotonic()
            if wait <= 0:
                break
            # wake up regularly so stop/restart requests are honoured quickly
            if self._stop.wait(min(wait, 0.5)) or self._restart.is_set():
                return None
            self.heartbeat = time.monotonic()
        self._next = time.monotonic() + interval
        try:
            temp, hum = self._query(cfg)
        except DeviceError as e:
            self._set_error(str(e))
            log.warning("[env] %s", e)
            return None
        ts = time.time()
        self.history.append((ts, temp, hum))
        return {"_ts": ts, "temperature_c": temp, "humidity_pct": hum}

    def close(self) -> None:
        if self.ser is not None:
            try:
                self.ser.close()
            finally:
                self.ser = None


class FakeEnvWorker(EnvWorker):
    def open(self) -> None:
        self.info = {"port": "simulated"}
        self._next = 0.0

    def _query(self, cfg):
        if (config.DATA_DIR / "sim_fail_env").exists():   # tests: simulate an unplugged sensor
            raise DeviceError("simulated failure")
        t = time.time()
        return round(27 + 2 * math.sin(t / 600), 1), round(70 + 5 * math.cos(t / 900), 1)

    def close(self) -> None:
        pass
