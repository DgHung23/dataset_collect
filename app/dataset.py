"""Read side of a session folder: timeline, time-range filtering, ZIP export."""
from __future__ import annotations

import csv
import io
import os
import re
import threading
import time
import zipfile
from pathlib import Path
from typing import Iterator

from .timefmt import file_stamp
from .util import parse_iso

_cache: dict[tuple, list[dict]] = {}
_cache_lock = threading.Lock()


def read_rows(path: Path) -> list[dict]:
    """CSV rows, cached until the file changes (size/mtime)."""
    try:
        st = path.stat()
    except OSError:
        return []
    key = (str(path), st.st_size, st.st_mtime_ns)
    with _cache_lock:
        if key in _cache:
            return _cache[key]
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    with _cache_lock:
        for k in [k for k in _cache if k[0] == str(path)]:
            del _cache[k]
        if len(_cache) > 40:
            _cache.clear()
        _cache[key] = rows
    return rows


def _ts(row: dict) -> float | None:
    try:
        return float(row["unix_ts"])
    except (KeyError, TypeError, ValueError):
        return None


def in_range(rows: list[dict], start: float | None, end: float | None) -> list[dict]:
    if start is None and end is None:
        return rows
    out = []
    for r in rows:
        t = _ts(r)
        if t is None:
            continue
        if (start is None or t >= start) and (end is None or t <= end):
            out.append(r)
    return out


EVENT_RE = re.compile(r"^(\S+) \[(\w+)\] (.*)$")


def events(path: Path) -> list[dict]:
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                m = EVENT_RE.match(line.strip())
                if m:
                    out.append({"ts": parse_iso(m.group(1)), "level": m.group(2).lower(), "msg": m.group(3)})
    except OSError:
        pass
    return out


def timeline(sess, bins: int = 240) -> dict:
    p = sess.path
    st = sess.state
    mode = sess.cfg["mode"]
    series: dict[str, list[float]] = {}
    ticks: list[list] = []
    if mode == "stream":
        for src in ("rgb", "thermal"):
            series[src] = [t for t in (_ts(r) for r in read_rows(p / "stream" / f"{src}_frames.csv")) if t]
    else:
        rows = read_rows(p / "manifest.csv")
        series["rgb"] = [t for r in rows if r.get("rgb_file") and (t := _ts(r))]
        series["thermal"] = [t for r in rows if (r.get("thermal_temp_file") or r.get("thermal_color_file")) and (t := _ts(r))]
        if len(rows) <= 4000:
            ticks = [[_ts(r), int(r["index"]), bool(r.get("missing"))] for r in rows if _ts(r)]
    env_rows = read_rows(p / "env.csv")
    env_pts = []
    step = max(1, len(env_rows) // 800)
    for r in env_rows[::step]:
        t = _ts(r)
        if t:
            env_pts.append([t, _f(r.get("temperature_c")), _f(r.get("humidity_pct"))])
    evs = [e for e in events(p / "events.log") if e["ts"]]

    all_t = [t for v in series.values() for t in v] + [e[0] for e in env_pts]
    start = sess.t0 or (min(all_t) if all_t else time.time())
    if all_t:
        start = min(start, min(all_t))
    active = st.get("status") in ("running", "waiting", "paused", "scheduled")
    end = time.time() if active else (max(all_t) if all_t else parse_iso(st.get("ended_at")) or time.time())
    end = max(end, start + 1)
    width = (end - start) / bins
    counts = {}
    for src, ts in series.items():
        c = [0] * bins
        for t in ts:
            i = int((t - start) / width)
            if 0 <= i < bins:
                c[i] += 1
            elif i == bins:
                c[-1] += 1
        counts[src] = c
    return {"start": start, "end": end, "bins": bins, "bin_s": width, "counts": counts,
            "totals": {k: len(v) for k, v in series.items()}, "env": env_pts, "ticks": ticks,
            "events": evs[-300:], "mode": mode, "timezone": st.get("timezone")}


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ ZIP export
class _Sink:
    def __init__(self) -> None:
        self.buf = bytearray()
        self.pos = 0

    def write(self, b) -> int:
        self.buf += b
        self.pos += len(b)
        return len(b)

    def tell(self) -> int:
        return self.pos

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        out = bytes(self.buf)
        self.buf.clear()
        return out


def _csv_bytes(rows: list[dict], cols: list[str]) -> bytes:
    b = io.StringIO()
    w = csv.DictWriter(b, fieldnames=cols, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    return b.getvalue().encode("utf-8")


def _header(path: Path) -> list[str]:
    with open(path, newline="", encoding="utf-8") as f:
        return next(csv.reader(f), [])


def export_plan(sess, start: float | None, end: float | None) -> list[tuple[str, Path | bytes]]:
    """Files to put in the ZIP: (relative name, path on disk or generated bytes)."""
    root = sess.path
    if start is None and end is None:
        plan = []
        for dirpath, _dirs, files in os.walk(root):
            for fn in sorted(files):
                if not fn.startswith(".tmp_"):
                    full = Path(dirpath) / fn
                    plan.append((full.relative_to(root).as_posix(), full))
        return plan
    plan: list[tuple[str, Path | bytes]] = []
    for fixed in ("README.txt", "session.json", "events.log"):
        if (root / fixed).exists():
            plan.append((fixed, root / fixed))
    files: dict[str, None] = {}
    csvs = [root / "timestamp.csv", root / "manifest.csv", root / "env.csv"] + sorted((root / "stream").glob("*.csv"))
    for cp in csvs:
        if not cp.exists():
            continue
        rows = in_range(read_rows(cp), start, end)
        plan.append((cp.relative_to(root).as_posix(), _csv_bytes(rows, _header(cp))))
        for r in rows:
            for k, v in r.items():
                if v and (k == "file" or k.endswith("_file")):
                    files[v] = None
    for rel in files:
        full = (root / rel).resolve()
        if str(full).startswith(str(root.resolve())) and full.is_file():
            plan.append((rel, full))
    note = (f"Time-range export of {sess.id}\nfrom {file_stamp(start) if start else '-'} "
            f"to {file_stamp(end) if end else '-'} (local time)\n"
            "CSV files contain only rows inside the range. Stream chunk/video files are included whole "
            "if any of their frames fall inside the range.\n")
    plan.append(("EXPORT_RANGE.txt", note.encode()))
    return plan


def zip_stream(plan: list[tuple[str, Path | bytes]], prefix: str) -> Iterator[bytes]:
    sink = _Sink()
    with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
        for rel, src in plan:
            arc = f"{prefix}/{rel}"
            if isinstance(src, bytes):
                zf.writestr(arc, src)
                yield sink.take()
                continue
            try:
                with open(src, "rb") as fsrc, zf.open(arc, "w", force_zip64=True) as dst:
                    while chunk := fsrc.read(1 << 20):
                        dst.write(chunk)
                        if len(sink.buf) > (4 << 20):
                            yield sink.take()
            except OSError:
                continue
            yield sink.take()
    yield sink.take()
