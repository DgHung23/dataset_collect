"""Upload the whole dataset folder to Google Drive, whenever the network is up.

The server records offline (e.g. at night there is no internet); this worker keeps a local
ledger of what is already on Drive and uploads everything new or changed as soon as Google is
reachable again. Recording never waits for it.

  * rclone does the transfers (resumable uploads, retries, Drive rate limits); remote
    DRIVE_REMOTE (default gdrive:fruit_collect = "My Drive/fruit_collect"), config file with the
    OAuth token in DATA_DIR/rclone/rclone.conf (chmod 600, never in git, never uploaded)
  * copy only: nothing on Drive is ever deleted or renamed, local deletions are not mirrored
  * ledger (sqlite): path -> size + mtime of the uploaded version; a file is uploaded again when
    it changed (manifest.csv / timestamp.csv / env.csv / events.log grow during a session)
  * images are written atomically, so they are complete when they appear; video segments that
    are still being written (modified in the last min_age_s seconds) wait for the next round
  * per-day folders whose content is fully uploaded and unchanged (folder mtime) are not
    re-statted every round, so the scan stays cheap for months of data
  * network check = TCP connect to www.googleapis.com:443; offline -> wait, online -> upload
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import socket
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

from . import config
from .notifier import notifier
from .util import mkdirs, now_iso, own

log = logging.getLogger(__name__)

RCLONE = shlex.split(os.environ.get("SYNC_RCLONE_BIN", "rclone"), posix=os.name != "nt")   # tests: a fake
REMOTE = os.environ.get("DRIVE_REMOTE", "gdrive:fruit_collect")
CONF_DIR = config.DATA_DIR / "rclone"
CONF = Path(os.environ.get("SYNC_RCLONE_CONFIG", CONF_DIR / "rclone.conf"))
CHECK_HOST = os.environ.get("SYNC_CHECK_HOST", "www.googleapis.com:443")
POLL_S = float(os.environ.get("SYNC_POLL_S", "30"))      # network check period while offline / idle
DB_PATH = config.DATA_DIR / "sync_state.sqlite"
# written in place over minutes (video segments): wait until unmodified for min_age_s. Everything else is
# either written atomically (images, npy, npz, json) or a small growing text file that is simply re-uploaded
IN_PLACE_EXT = {".mkv", ".avi", ".mp4"}
DAY_DIR = re.compile(r"^(\d{4}-\d{2}-\d{2}|\d{2})$")     # per-day / per-hour data folders
BATCH = 2000


def _is_local_remote() -> bool:
    """Tests use a plain folder as the 'Drive'."""
    return os.path.isabs(REMOTE)


def _remote_name() -> str:
    return REMOTE.split(":", 1)[0]


def _parse_token(text: str) -> dict:
    """Accept the raw token JSON or the whole output of `rclone authorize "drive"`."""
    text = (text or "").strip()
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b < a:
        raise ValueError("no token JSON found")
    tok = json.loads(text[a:b + 1])
    if not isinstance(tok, dict) or not tok.get("refresh_token"):
        raise ValueError("token has no refresh_token (paste everything rclone authorize printed)")
    return tok


class DriveSync:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._force = False
        self._full = False
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._mailed = False
        self.st: dict = {
            "state": "starting", "remote": REMOTE, "configured": False, "rclone": None, "online": None,
            "offline_since": None, "last_online": None, "pending_files": 0, "pending_bytes": 0, "young_files": 0,
            "uploaded_files": 0, "uploaded_bytes": 0, "last_scan": None, "last_sync_start": None,
            "last_sync_end": None, "last_ok": None, "last_error": "", "failures": 0, "progress": None,
            "next_run": None, "quota": None,
        }

    # ------------------------------------------------------------------ api
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run_safe, name="drive-sync", daemon=True)
        self._thread.start()
        config.settings.on_change(lambda changed, _o, _n: self._wake.set() if "sync" in changed else None)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        p = self._proc
        if p and p.poll() is None:
            p.terminate()
        if self._thread:
            self._thread.join(10)

    def status(self) -> dict:
        with self._lock:
            return dict(self.st)

    def run_now(self, full: bool = False) -> None:
        """Start a round now; full=True forgets the ledger (Drive is compared file by file again)."""
        self._force = True
        self._full = self._full or full
        self._wake.set()

    def configured(self) -> bool:
        if _is_local_remote():
            return True
        try:
            return f"[{_remote_name()}]" in CONF.read_text(encoding="utf-8")
        except OSError:
            return False

    def install_token(self, token_text: str, client_id: str = "", client_secret: str = "") -> dict:
        """Write the rclone config for the Drive remote and check it with `rclone about`."""
        tok = _parse_token(token_text)
        lines = [f"[{_remote_name()}]", "type = drive", "scope = drive"]
        if client_id.strip():
            lines += [f"client_id = {client_id.strip()}", f"client_secret = {client_secret.strip()}"]
        lines.append("token = " + json.dumps(tok, separators=(",", ":")))
        mkdirs(CONF_DIR)
        os.chmod(CONF_DIR, 0o700)
        tmp = CONF.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, CONF)
        os.chmod(CONF, 0o600)
        about = self._about()
        if about is None:
            raise ValueError("token saved but Google Drive did not answer: " + (self.st.get("last_error") or "?"))
        with self._lock:
            self.st.update(configured=True, last_error="", failures=0)
        self.run_now()
        return about

    # ------------------------------------------------------------- internal
    def _set(self, **kw) -> None:
        with self._lock:
            self.st.update(kw)

    def _online(self) -> bool:
        if not CHECK_HOST:
            return True
        host, _, port = CHECK_HOST.rpartition(":")
        try:
            with socket.create_connection((host, int(port)), timeout=6):
                return True
        except OSError:
            return False

    def _rclone_base(self) -> list[str]:
        cmd = list(RCLONE)
        if not _is_local_remote():
            cmd += ["--config", str(CONF)]
        return cmd

    def _about(self) -> dict | None:
        """Drive quota (total / used / free bytes); None when Drive is not reachable."""
        if _is_local_remote():
            return {}
        try:
            r = subprocess.run(self._rclone_base() + ["about", f"{_remote_name()}:", "--json",
                                                      "--contimeout", "15s", "--timeout", "30s"],
                               capture_output=True, text=True, timeout=90)
        except (OSError, subprocess.TimeoutExpired) as e:
            self._set(last_error=str(e))
            return None
        if r.returncode != 0:
            self._set(last_error=_last_line(r.stderr))
            return None
        try:
            q = json.loads(r.stdout)
        except ValueError:
            return None
        self._set(quota={**q, "checked": now_iso()})
        return q

    def _open_db(self) -> sqlite3.Connection:
        mkdirs(config.DATA_DIR)
        db = sqlite3.connect(DB_PATH)
        own(DB_PATH)                       # host user can read / back it up (the token stays root-only)
        db.execute("CREATE TABLE IF NOT EXISTS files(dir TEXT, name TEXT, size INTEGER, mtime INTEGER, at REAL,"
                   " PRIMARY KEY(dir, name))")
        db.execute("CREATE TABLE IF NOT EXISTS dirs(dir TEXT PRIMARY KEY, mtime INTEGER)")
        db.commit()
        n, b = db.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM files").fetchone()
        self._set(uploaded_files=n, uploaded_bytes=b)
        return db

    def _run_safe(self) -> None:
        try:
            r = subprocess.run([*RCLONE, "version"], capture_output=True, text=True, timeout=30)
            self._set(rclone=(r.stdout.splitlines() or ["?"])[0].strip())
        except (OSError, subprocess.TimeoutExpired):
            self._set(state="no_rclone", last_error=f"{RCLONE} not found")
            log.warning("drive sync disabled: rclone not found")
            return
        while not self._stop.is_set():
            try:
                self._run()
            except Exception as e:  # never let the sync thread die; retry in a minute
                log.exception("drive sync loop failed")
                self._set(state="error", last_error=str(e))
                self._wake.wait(60)

    def _run(self) -> None:
        db = self._open_db()
        next_run = 0.0
        last_about = 0.0
        was_online: bool | None = None
        try:
            while not self._stop.is_set():
                cfg = config.settings.get("sync")
                configured = self.configured()
                self._set(configured=configured)
                if not cfg.get("enabled"):
                    self._set(state="disabled", progress=None)
                    self._sleep(POLL_S)
                    continue
                if not configured:
                    self._set(state="not_configured")
                    self._sleep(POLL_S)
                    continue
                online = self._online()
                now = time.time()
                with self._lock:
                    if online:
                        self.st.update(online=True, last_online=now_iso(), offline_since=None)
                    else:
                        self.st["online"] = False
                        self.st["offline_since"] = self.st["offline_since"] or now_iso()
                came_back = online and was_online is False
                if came_back:
                    log.info("network is back - uploading")
                was_online = online
                if self._full:
                    db.execute("DELETE FROM files")
                    db.execute("DELETE FROM dirs")
                    db.commit()
                    self._full = False
                    self._set(uploaded_files=0, uploaded_bytes=0)
                due = self._force or came_back or now >= next_run
                if due:
                    self._force = False
                    ok = self._round(db, cfg, online)
                    interval = max(1.0, float(cfg.get("interval_min", 5))) * 60
                    fails = self.st["failures"]
                    next_run = time.time() + (interval if ok else min(1800.0, 60.0 * 2 ** min(fails, 5)))
                    self._set(next_run=now_iso(next_run))
                if online and time.time() - last_about > 3600:
                    last_about = time.time()
                    self._check_quota()
                if not online:
                    self._set(state="offline", progress=None)
                elif self.st["state"] not in ("error", "auth_error"):
                    self._set(state="pending" if self.st["pending_files"] or self.st["young_files"] else "idle")
                self._sleep(min(POLL_S, max(1.0, next_run - time.time())))
        finally:
            db.close()

    def _sleep(self, s: float) -> None:
        self._wake.wait(s)
        self._wake.clear()

    def _check_quota(self) -> None:
        q = self._about()
        if not q or not q.get("total"):
            return
        free = q.get("free", q["total"] - q.get("used", 0))
        if free < 2e9:
            notifier.notify("Google Drive almost full",
                            f"Only {free / 1e9:.1f} GB left on the Drive account used for the dataset upload.\n"
                            "New data keeps being recorded locally, but uploads will fail once Drive is full.",
                            key="drive-quota", level="warning")

    # ----------------------------------------------------------- one round
    def _scan(self, db: sqlite3.Connection, min_age: float):
        """Files that are not on Drive in their current version -> [(dir, name, size, mtime_ns)]."""
        root = config.DATASET_DIR
        done_dirs = dict(db.execute("SELECT dir, mtime FROM dirs"))
        pending: list[tuple[str, str, int, int]] = []
        young = 0
        day_dirs: dict[str, tuple[int, bool]] = {}   # day folder -> (mtime_ns, has files still being written)
        now = time.time()
        stack = [""]
        while stack:
            rel = stack.pop()
            path = root / rel if rel else root
            try:
                dm = os.stat(path).st_mtime_ns        # before listing: a file added later changes it
                entries = list(os.scandir(path))
            except OSError:
                continue
            files = []
            for e in entries:
                if e.is_dir(follow_symlinks=False):
                    stack.append(f"{rel}/{e.name}" if rel else e.name)
                elif e.is_file(follow_symlinks=False) and not e.name.startswith("."):  # .tmp_* = being written
                    files.append(e)
            is_day = bool(rel) and bool(DAY_DIR.match(rel.rsplit("/", 1)[-1]))
            if is_day and done_dirs.get(rel) == dm:
                continue                              # unchanged since it was completely uploaded
            known = {n: (s, m) for n, s, m in db.execute("SELECT name, size, mtime FROM files WHERE dir=?", (rel,))}
            has_young = False
            for e in files:
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if known.get(e.name) == (st.st_size, st.st_mtime_ns):
                    continue
                if os.path.splitext(e.name)[1].lower() in IN_PLACE_EXT and now - st.st_mtime < min_age:
                    young += 1                        # e.g. a video segment still being recorded
                    has_young = True
                    continue
                pending.append((rel, e.name, st.st_size, st.st_mtime_ns))
            if is_day:
                day_dirs[rel] = (dm, has_young)
        return pending, young, day_dirs

    def _round(self, db: sqlite3.Connection, cfg: dict, online: bool) -> bool:
        t0 = time.time()
        pending, young, day_dirs = self._scan(db, float(cfg.get("min_age_s", 30)))
        self._set(pending_files=len(pending), pending_bytes=sum(p[2] for p in pending), young_files=young,
                  last_scan=now_iso(), scan_s=round(time.time() - t0, 2))
        if not online:
            return True
        if not pending:
            self._mark_dirs(db, day_dirs, set())
            self._ok()
            return True
        self._set(state="uploading", last_sync_start=now_iso())
        log.info("drive sync: uploading %d files (%.1f MB)", len(pending), sum(p[2] for p in pending) / 1e6)
        done: set[tuple[str, str]] = set()
        ok = True
        for i in range(0, len(pending), BATCH):
            if self._stop.is_set() or not config.settings.get("sync").get("enabled"):
                break                                 # service stopping / sync switched off: not a failure
            batch = pending[i:i + BATCH]
            ok, got = self._copy(batch, cfg, len(done), len(pending))
            now = time.time()
            rows = [(d, n, s, m, now) for (d, n, s, m) in batch if (d, n) in got]
            db.executemany("INSERT OR REPLACE INTO files(dir, name, size, mtime, at) VALUES (?,?,?,?,?)", rows)
            db.commit()
            done |= got
            with self._lock:
                self.st["uploaded_files"] = db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
                self.st["uploaded_bytes"] = db.execute("SELECT COALESCE(SUM(size),0) FROM files").fetchone()[0]
                left = [p for p in pending if (p[0], p[1]) not in done]
                self.st["pending_files"], self.st["pending_bytes"] = len(left), sum(p[2] for p in left)
            if not ok:
                break
        self._mark_dirs(db, day_dirs, {(d, n) for (d, n, _s, _m) in pending if (d, n) not in done})
        self._set(last_sync_end=now_iso(), progress=None)
        if ok and len(done) < len(pending):
            self._set(state="pending")
        elif ok:
            log.info("drive sync: %d files uploaded in %.0fs", len(done), time.time() - t0)
            self._ok()
        else:
            self._fail()
        return ok

    def _mark_dirs(self, db: sqlite3.Connection, day_dirs: dict, left: set) -> None:
        """Remember day folders that are fully on Drive (skipped until their mtime changes)."""
        left_dirs = {d for d, _n in left}
        rows = [(d, m) for d, (m, has_young) in day_dirs.items() if not has_young and d not in left_dirs]
        db.executemany("INSERT OR REPLACE INTO dirs(dir, mtime) VALUES (?,?)", rows)
        db.commit()

    def _copy(self, batch: list, cfg: dict, done_before: int, total: int) -> tuple[bool, set]:
        """One rclone copy of a list of files. Returns (exit ok, {(dir, name) copied})."""
        mkdirs(CONF_DIR)
        lst = CONF_DIR / "files-from.txt"
        lst.write_text("\n".join(f"{d}/{n}" if d else n for d, n, _s, _m in batch) + "\n", encoding="utf-8")
        cmd = self._rclone_base() + [
            "copy", str(config.DATASET_DIR), REMOTE, "--files-from-raw", str(lst),
            "--use-json-log", "--log-level", "INFO", "--stats", "5s", "--stats-log-level", "NOTICE",
            "--transfers", str(int(cfg.get("transfers", 4))), "--checkers", "8",
            "--retries", "2", "--low-level-retries", "5", "--contimeout", "20s", "--timeout", "120s",
            "--local-no-check-updated", "--no-update-dir-modtime"]
        if cfg.get("bwlimit"):
            cmd += ["--bwlimit", str(cfg["bwlimit"])]
        by_rel = {(f"{d}/{n}" if d else n): (d, n) for d, n, _s, _m in batch}
        got: set[tuple[str, str]] = set()
        errors: list[str] = []
        try:
            self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                          encoding="utf-8", errors="replace")
        except OSError as e:
            self._set(last_error=str(e))
            return False, got
        assert self._proc.stderr is not None
        for line in self._proc.stderr:
            try:
                ev = json.loads(line)
            except ValueError:
                if line.strip():
                    errors.append(line.strip())
                continue
            msg = str(ev.get("msg", ""))
            obj = ev.get("object")
            if obj in by_rel and (msg.startswith("Copied") or msg.startswith("Updated modification time")):
                got.add(by_rel[obj])
            elif ev.get("level") in ("error", "critical"):
                errors.append((f"{obj}: " if obj else "") + msg.strip())
            if isinstance(ev.get("stats"), dict):
                s = ev["stats"]
                self._set(progress={"files_done": done_before + int(s.get("transfers", 0)), "files_total": total,
                                    "bytes": s.get("bytes", 0), "bytes_total": s.get("totalBytes", 0),
                                    "speed": s.get("speed", 0), "errors": s.get("errors", 0)})
        rc = self._proc.wait()
        self._proc = None
        if rc == 0:
            return True, set(by_rel.values())
        err = errors[-1] if errors else f"rclone exit code {rc}"
        self._set(last_error=err[:500])
        log.warning("drive sync: rclone exit %s: %s", rc, err)
        return False, got

    def _ok(self) -> None:
        with self._lock:
            had = self.st["failures"]
            self.st.update(failures=0, last_ok=now_iso(), last_error="", state="idle")
        if had and self._mailed:
            notifier.clear_key("drive-sync")
            notifier.notify("Google Drive upload working again", "Uploads to Google Drive succeed again.",
                            key="drive-sync-ok", level="info")
            self._mailed = False

    def _fail(self) -> None:
        with self._lock:
            self.st["failures"] += 1
            fails, err = self.st["failures"], self.st["last_error"]
            auth = any(k in err.lower() for k in ("invalid_grant", "unauthorized", "token", "oauth"))
            self.st["state"] = "auth_error" if auth else "error"
        # offline at night is normal; mail only when Google is reachable and uploads still fail
        if fails >= 3 or auth:
            what = ("The Google authorization is no longer valid - connect the Drive account again in the web UI "
                    "(System settings > Google Drive)." if auth else "Uploads keep failing although the network is up.")
            self._mailed = notifier.notify("Google Drive upload failing",
                                           f"{what}\nLast error: {err}\nFailures in a row: {fails}\n"
                                           "Recording continues; files wait locally and are uploaded later.",
                                           key="drive-sync", level="warning") or self._mailed


def _last_line(text: str) -> str:
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1][:500] if lines else ""


sync = DriveSync()
