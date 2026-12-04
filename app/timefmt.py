"""Time stamping helpers used for file names, manifests and image metadata.

All times are server local time (container uses the host time zone); the UTC
offset is always written next to them so data stays unambiguous.
"""
from __future__ import annotations

import struct
import time
import zlib
from datetime import datetime, timezone


def local_dt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts).astimezone()


def file_stamp(ts: float) -> str:
    """Sortable, filesystem-safe stamp: 2026-12-04_17-45-57.801"""
    dt = local_dt(ts)
    return dt.strftime("%Y-%m-%d_%H-%M-%S") + f".{dt.microsecond // 1000:03d}"


def day_folder(ts: float) -> str:
    return local_dt(ts).strftime("%Y-%m-%d")


def tz_info() -> dict:
    dt = datetime.now().astimezone()
    off = dt.strftime("%z")
    return {"name": dt.tzname() or "", "utc_offset": f"{off[:3]}:{off[3:]}"}


def time_columns(ts: float, t0: float | None, prev: float | None) -> dict:
    """Extra time features stored with every sample (handy for time-series models)."""
    dt = local_dt(ts)
    out = {
        "date": dt.strftime("%Y-%m-%d"),
        "time": dt.strftime("%H:%M:%S.") + f"{dt.microsecond // 1000:03d}",
        "utc": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(ts * 1000) % 1000:03d}Z",
        "hour_of_day": round(dt.hour + dt.minute / 60 + dt.second / 3600, 4),
        "elapsed_s": round(ts - t0, 3) if t0 else "",
        "day_index": (int((dt.date() - local_dt(t0).date()).days) + 1) if t0 else "",
        "dt_prev_s": round(ts - prev, 3) if prev else "",
    }
    return out


# --------------------------------------------------------------- JPEG EXIF
def _tiff(entries: list[tuple[int, int, int, bytes]], exif_entries: list[tuple[int, int, int, bytes]]) -> bytes:
    """Little-endian TIFF with IFD0 (+ pointer) and an Exif sub-IFD. Values are pre-encoded bytes."""
    def ifd_size(n):
        return 2 + 12 * n + 4

    ifd0_entries = entries + [(0x8769, 4, 1, b"")]  # ExifIFDPointer, value patched below
    ifd0_off = 8
    data0_off = ifd0_off + ifd_size(len(ifd0_entries))
    data0 = b"".join(v for (_, _, _, v) in entries if len(v) > 4)
    exif_off = data0_off + len(data0)
    data1_off = exif_off + ifd_size(len(exif_entries))

    def build(ents, data_start, extra=None):
        out = struct.pack("<H", len(ents))
        blob = b""
        for tag, typ, cnt, val in ents:
            if tag == 0x8769 and extra is not None:
                out += struct.pack("<HHII", tag, typ, cnt, extra)
            elif len(val) > 4:
                out += struct.pack("<HHII", tag, typ, cnt, data_start + len(blob))
                blob += val
            else:
                out += struct.pack("<HHI", tag, typ, cnt) + val.ljust(4, b"\0")
        return out + struct.pack("<I", 0), blob

    ifd0, blob0 = build(ifd0_entries, data0_off, extra=exif_off)
    ifd1, blob1 = build(exif_entries, data1_off)
    return b"II*\0" + struct.pack("<I", ifd0_off) + ifd0 + blob0 + ifd1 + blob1


def _ascii(s: str) -> tuple[int, int, bytes]:
    b = s.encode("ascii") + b"\0"
    return 2, len(b), b


def jpeg_add_exif(jpg: bytes, ts: float, description: str = "") -> bytes:
    """Insert an EXIF block with DateTimeOriginal / SubSec / OffsetTime into a JPEG."""
    dt = local_dt(ts)
    stamp = dt.strftime("%Y:%m:%d %H:%M:%S")
    off = dt.strftime("%z")
    off = f"{off[:3]}:{off[3:]}"
    sub = f"{dt.microsecond // 1000:03d}"
    ifd0 = [(0x0132, *_ascii(stamp))]
    if description:
        ifd0.insert(0, (0x010E, *_ascii(description.encode("ascii", "replace").decode())))
    exif = [(0x9003, *_ascii(stamp)), (0x9004, *_ascii(stamp)), (0x9011, *_ascii(off)),
            (0x9291, *_ascii(sub)), (0x9292, *_ascii(sub))]
    ifd0.sort(key=lambda e: e[0])
    tiff = _tiff(ifd0, exif)
    app1 = b"\xff\xe1" + struct.pack(">H", len(tiff) + 8) + b"Exif\0\0" + tiff
    if not jpg.startswith(b"\xff\xd8"):
        return jpg
    pos = 2
    if jpg[2:4] == b"\xff\xe0":  # keep JFIF APP0 first
        pos = 4 + struct.unpack(">H", jpg[4:6])[0]
    return jpg[:pos] + app1 + jpg[pos:]


# ---------------------------------------------------------------- PNG text
def png_add_text(png: bytes, items: dict[str, str]) -> bytes:
    """Insert tEXt chunks right after IHDR."""
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        return png
    ihdr_end = 8 + 8 + struct.unpack(">I", png[8:12])[0] + 4
    chunks = b""
    for k, v in items.items():
        data = k.encode("latin-1") + b"\0" + v.encode("latin-1", "replace")
        chunks += struct.pack(">I", len(data)) + b"tEXt" + data + struct.pack(">I", zlib.crc32(b"tEXt" + data) & 0xFFFFFFFF)
    return png[:ihdr_end] + chunks + png[ihdr_end:]


def png_time_meta(ts: float, extra: dict[str, str] | None = None) -> dict[str, str]:
    dt = local_dt(ts)
    d = {"Creation Time": dt.isoformat(timespec="milliseconds"), "UnixTime": f"{ts:.3f}"}
    if extra:
        d.update(extra)
    return d


def now() -> float:
    return time.time()
