"""Notifications: Slack (the portal's existing notify_slack sender), email (SMTP), Discord and Telegram.

    notifications:
      events: [order, fill, error, risk, trade]      # which kinds are sent
      slack:    {enabled: true}                      # uses SLACK_WEBHOOK, as the rest of the portal does
      email:    {enabled: false, smtp_host: ${SMTP_HOST}, smtp_port: 587, username: ${SMTP_USER},
                 password: ${SMTP_PASSWORD}, sender: bot@example.com, recipients: [me@example.com]}
      discord:  {enabled: false, webhook_url: ${DISCORD_WEBHOOK_URL}}
      telegram: {enabled: false, bot_token: ${TELEGRAM_BOT_TOKEN}, chat_id: ${TELEGRAM_CHAT_ID}}

notify() only queues; one background thread delivers, retries network errors twice and never raises, so a slow
or failing channel can never delay an order (same contract as notify_slack.send_slack).
"""

from __future__ import annotations

import queue
import smtplib
import threading
import time
from email.message import EmailMessage

import requests

from app.services.framework.core.logging import get_logger

TIMEOUT = 10
log = get_logger("notifications")


def slack_channel(cfg: dict):
    def send(text: str) -> None:
        from app.services.notify_slack import send_slack
        send_slack(text)
    return send


def discord_channel(cfg: dict):
    def send(text: str) -> None:
        r = requests.post(cfg["webhook_url"], json={"content": text[:1900]}, timeout=TIMEOUT)
        r.raise_for_status()
    return send


def telegram_channel(cfg: dict):
    def send(text: str) -> None:
        r = requests.post(f"https://api.telegram.org/bot{cfg['bot_token']}/sendMessage",
                          json={"chat_id": cfg["chat_id"], "text": text[:4000]}, timeout=TIMEOUT)
        r.raise_for_status()
    return send


def email_channel(cfg: dict):
    def send(text: str) -> None:
        msg = EmailMessage()
        msg["Subject"] = f"Trading framework: {text[:80]}"
        msg["From"] = cfg["sender"]
        msg["To"] = ", ".join(cfg["recipients"])
        msg.set_content(text)
        with smtplib.SMTP(cfg["smtp_host"], int(cfg.get("smtp_port", 587)), timeout=TIMEOUT) as smtp:
            if cfg.get("use_tls", True):
                smtp.starttls()
            if cfg.get("username"):
                smtp.login(cfg["username"], cfg["password"])
            smtp.send_message(msg)
    return send


FACTORIES = {"slack": slack_channel, "email": email_channel, "discord": discord_channel, "telegram": telegram_channel}
REQUIRED = {"discord": ("webhook_url",), "telegram": ("bot_token", "chat_id"),
            "email": ("smtp_host", "sender", "recipients")}


class Notifier:
    def __init__(self, cfg: dict | None = None, channels: dict | None = None, sleep=time.sleep):
        cfg = cfg or {}
        self.events = set(cfg.get("events") or [])
        self.channels: dict = {}
        self.skipped: dict[str, str] = {}
        self._sleep = sleep
        if channels is not None:
            self.channels = dict(channels)
        else:
            for name, factory in FACTORIES.items():
                c = cfg.get(name) or {}
                if not c.get("enabled"):
                    continue
                missing = [k for k in REQUIRED.get(name, ()) if not c.get(k)]
                if missing:
                    self.skipped[name] = f"missing {', '.join(missing)}"
                    continue
                self.channels[name] = factory(c)
        self._queue: queue.Queue = queue.Queue(maxsize=1000)
        self._thread: threading.Thread | None = None
        self.sent = 0
        self.failed = 0

    def notify(self, kind: str, message: str) -> None:
        if not self.channels or (self.events and kind not in self.events):
            return
        try:
            self._ensure_worker()
            self._queue.put_nowait(message)
        except queue.Full:
            log.event("error", "notification queue full - dropping a message", level="warning")

    def _ensure_worker(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="framework-notify", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while True:
            message = self._queue.get()
            try:
                self.deliver(message)
            finally:
                self._queue.task_done()

    def deliver(self, message: str) -> None:
        for name, send in self.channels.items():
            for attempt in range(3):
                try:
                    send(message)
                    self.sent += 1
                    break
                except Exception as exc:
                    if attempt == 2:
                        self.failed += 1
                        log.event("error", f"{name} notification failed: {type(exc).__name__}: {exc}",
                                  level="warning")
                    else:
                        self._sleep(2 ** attempt)

    def flush(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.05)
        return not self._queue.unfinished_tasks

    def status(self) -> dict:
        return {"channels": sorted(self.channels), "skipped": self.skipped, "events": sorted(self.events),
                "sent": self.sent, "failed": self.failed}
