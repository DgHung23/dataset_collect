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

    def notify(self, subject: str, body: str, key: str | None = None, level: str = "info", force: bool = False,
               category: str | None = None) -> bool:
        """Queue a mail. Returns False when it was suppressed (de-duplication or category switched off)."""
        n = config.settings.get("notify")
        now = time.time()
        if category and not (n.get("events") or {}).get(category, True):
            self._record(level, subject, body, f"not sent (mail type '{category}' is off)")
            return False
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

    def _send(self, subject: str, body: str, level: str, event_time: str | None = None) -> None:
        n = config.settings.get("notify")
        msg = EmailMessage()
        tag = {"error": "ERROR", "warning": "WARN"}.get(level, "INFO")
        msg["Subject"] = f"[{config.INSTANCE_NAME}][{tag}] {subject}"
        msg["From"] = n["smtp_user"]
        msg["To"] = ", ".join(n["recipients"])
        when = (f"Event time: {event_time} (sent late at {now_iso()}: the server had no internet)"
                if event_time else f"Time: {now_iso()}")
        msg.set_content(f"{body}\n\n--\nHost: {socket.gethostname()}\n{when}\n")
        with smtplib.SMTP(n.get("smtp_host", "smtp.gmail.com"), int(n.get("smtp_port", 587)), timeout=20) as s:
            s.ehlo()
            s.starttls()
            s.ehlo()
            s.login(n["smtp_user"], config.SMTP_PASSWORD)
            s.send_message(msg)

    def _run(self) -> None:
        """Send queued mails in order. Without internet (e.g. at night) they wait and are sent as
        soon as Gmail is reachable again (retry 5 s, 15 s, 45 s ... then every 10 min, up to 24 h)."""
        waiting: list[dict] = []
        while True:
            timeout = None if not waiting else max(0.5, waiting[0]["next"] - time.time())
            try:
                subject, body, level, entry = self._q.get(timeout=timeout)
                waiting.append({"subject": subject, "body": body, "level": level, "entry": entry,
                                "queued": time.time(), "next": 0.0, "tries": 0})
            except queue.Empty:
                pass
            while waiting and waiting[0]["next"] <= time.time():
                m = waiting[0]
                try:
                    late = time.time() - m["queued"] > 120
                    self._send(m["subject"], m["body"], m["level"], m["entry"]["time"] if late else None)
                    m["entry"]["status"] = "sent" + (" (delayed: no network)" if late else "")
                    waiting.pop(0)
                except Exception as e:  # network / SMTP down: keep the mail, try again later
                    m["tries"] += 1
                    if time.time() - m["queued"] > 24 * 3600:
                        m["entry"]["status"] = f"failed after 24 h: {e}"
                        waiting.pop(0)
                        continue
                    delay = min(600.0, 5.0 * 3 ** (m["tries"] - 1))
                    for w in waiting:            # keep the order: everything waits for the first one
                        w["next"] = time.time() + delay
                    m["entry"]["status"] = f"waiting for network (try {m['tries']}): {e}"
                    log.warning("mail send failed (%s), %d mail(s) waiting, retry in %.0fs", e, len(waiting), delay)
                    break


notifier = Notifier()
