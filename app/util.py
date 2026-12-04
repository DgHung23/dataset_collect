"""Small filesystem / time helpers shared by the whole app."""
from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# When the service runs as root inside Docker, files it writes would belong to
# root on the host. PUID/PGID make them belong to the normal host user instead.
_PUID = int(os.environ.get("PUID", "-1"))
_PGID = int(os.environ.get("PGID", "-1"))
_CHOWN = _PUID >= 0 and hasattr(os, "geteuid") and os.geteuid() == 0


def own(path: Path | str) -> None:
    if _CHOWN:
        try:
            os.chown(path, _PUID, _PGID)
        except OSError:
            pass


def own_tree(path: Path | str) -> None:
    """Hand a whole directory tree to PUID/PGID (fixes files made by third-party code)."""
    if not _CHOWN or not os.path.exists(path):
        return
    own(path)
    for root, dirs, files in os.walk(path):
        for n in dirs + files:
            own(os.path.join(root, n))


def mkdirs(path: Path) -> Path:
    """mkdir -p that also hands every created directory to PUID/PGID."""
    path = Path(path)
    missing = []
    p = path
    while not p.exists():
        missing.append(p)
        if p.parent == p:
            break
        p = p.parent
    path.mkdir(parents=True, exist_ok=True)
    for m in reversed(missing):
        own(m)
    return path


def atomic_write_bytes(path: Path, data: bytes, fsync: bool = True) -> None:
    """Write to a temp file in the same dir, then rename: never leaves a half file."""
    path = Path(path)
    mkdirs(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp_", suffix=path.suffix)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            if fsync:
                os.fsync(f.fileno())
        os.chmod(tmp, 0o644)  # mkstemp creates 0600; datasets should be readable by the group
        os.replace(tmp, path)
        own(path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, obj: Any) -> None:
    atomic_write_bytes(Path(path), json.dumps(obj, indent=2, ensure_ascii=False, default=str).encode("utf-8"))


def read_json(path: Path, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def now_iso(ts: float | None = None) -> str:
    """Local time with UTC offset, millisecond precision."""
    dt = datetime.fromtimestamp(ts if ts is not None else time.time()).astimezone()
    return dt.isoformat(timespec="milliseconds")


def utc_iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc).isoformat(timespec="milliseconds")


def parse_iso(s: str | None) -> float | None:
    """Parse an ISO string (naive = server local time) into a unix timestamp."""
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()  # interpret as local time
    return dt.timestamp()


def disk_free_gb(path: Path) -> float:
    try:
        return shutil.disk_usage(path).free / 1e9
    except OSError:
        return -1.0


def dir_size_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def safe_name(s: str, maxlen: int = 60) -> str:
    keep = []
    for ch in s.strip():
        if ch.isalnum() or ch in "-_":
            keep.append(ch)
        elif ch in " .":
            keep.append("_")
    out = "".join(keep).strip("_")
    return out[:maxlen] or "session"


def deep_merge(base: dict, patch: dict) -> dict:
    out = dict(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def stop_aware_sleep(event, seconds: float) -> bool:
    """Sleep up to `seconds`; return True if `event` got set meanwhile."""
    if seconds <= 0:
        return event.is_set()
    return event.wait(seconds)
