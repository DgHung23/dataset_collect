"""E-mail notifications (Gmail SMTP + app password) with de-duplication.

Mails go through a background queue so a slow / failing SMTP server never
blocks capture. Each alert has a `key`; the same key is not re-sent more
often than `repeat_after_min` unless `force=True`.
"""
from __future__ import annotations

import collections
import logging
import queue
import smtplib
import socket
import threading
import time
from email.message import EmailMessage

from . import config
from .util import now_iso

log = logging.getLogger(__name__)


class Notifier:
    def __init__(self) -> None:
        self._q: queue.Queue = queue.Queue(maxsize=500)
        self._last_sent: dict[str, float] = {}
        self.history: collections.deque = collections.deque(maxlen=200)
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="notifier", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------------ api
    def configured(self) -> bool:
        n = config.settings.get("notify")
        return bool(n.get("enabled") and n.get("smtp_user") and config.SMTP_PASSWORD and n.get("recipients"))

    def notify(self, subject: str, body: str, key: str | None = None, level: str = "info", force: bool = False) -> bool:
        """Queue a mail. Returns False when it was suppressed by de-duplication."""
        n = config.settings.get("notify")
        now = time.time()
        if key and not force:
            with self._lock:
                last = self._last_sent.get(key, 0)
                if now - last < float(n.get("repeat_after_min", 60)) * 60:
                    self._record(level, subject, body, "suppressed (duplicate)")
                    return False
                self._last_sent[key] = now
        if key and force:
            with self._lock:
                self._last_sent[key] = now
        entry = self._record(level, subject, body, "queued" if self.configured() else "not sent (mail not configured)")
        if self.configured():
            try:
                self._q.put_nowait((subject, body, level, entry))
            except queue.Full:
                entry["status"] = "dropped (queue full)"
        return True

    def clear_key(self, key: str) -> None:
        """Allow an alert to fire again right away (e.g. after recovery)."""
        with self._lock:
            self._last_sent.pop(key, None)

    def send_test(self) -> tuple[bool, str]:
        """Synchronous test mail, returns (ok, message) for the UI."""
        n = config.settings.get("notify")
        if not n.get("smtp_user") or not config.SMTP_PASSWORD:
            return False, "SMTP user or SMTP_PASSWORD (.env) missing"
        if not n.get("recipients"):
            return False, "No recipients configured"
        try:
            self._send(f"[{config.INSTANCE_NAME}] Test notification",
                       "This is a test mail from the dataset collection server.\n"
                       f"Host: {socket.gethostname()}\nTime: {now_iso()}\n", "info")
            self._record("info", "Test notification", "", "sent")
            return True, "Sent to " + ", ".join(n["recipients"])
        except Exception as e:  # report every SMTP failure to the UI
            self._record("error", "Test notification", "", f"failed: {e}")
            return False, str(e)

    # ------------------------------------------------------------- internal
    def _record(self, level, subject, body, status) -> dict:
        entry = {"time": now_iso(), "level": level, "subject": subject, "body": body, "status": status}
        self.history.appendleft(entry)
        log.log(logging.WARNING if level in ("warning", "error") else logging.INFO, "notify[%s] %s (%s)", level, subject, status)
        return entry

    def _send(self, subject: str, body: str, level: str) -> None:
        n = config.settings.get("notify")
        msg = EmailMessage()
        tag = {"error": "ERROR", "warning": "WARN"}.get(level, "INFO")
        msg["Subject"] = f"[{config.INSTANCE_NAME}][{tag}] {subject}"
        msg["From"] = n["smtp_user"]
        msg["To"] = ", ".join(n["recipients"])
        msg.set_content(f"{body}\n\n--\nHost: {socket.gethostname()}\nTime: {now_iso()}\n")
        with smtplib.SMTP(n.get("smtp_host", "smtp.gmail.com"), int(n.get("smtp_port", 587)), timeout=20) as s:
            s.ehlo()
            s.starttls()
            s.ehlo()
            s.login(n["smtp_user"], config.SMTP_PASSWORD)
            s.send_message(msg)

    def _run(self) -> None:
        while True:
            subject, body, level, entry = self._q.get()
            delay = 5.0
            for attempt in range(4):  # retry: network to Gmail may be briefly down too
                try:
                    self._send(subject, body, level)
                    entry["status"] = "sent"
                    break
                except Exception as e:  # keep retrying any SMTP / network error
                    entry["status"] = f"retrying ({attempt + 1}): {e}"
                    log.warning("mail send failed (%s), retry in %.0fs", e, delay)
                    time.sleep(delay)
                    delay *= 3
            else:
                entry["status"] = "failed"


notifier = Notifier()
