"""Slack notifications through an Incoming Webhook, sent from a background thread.

send_slack() only queues the message and returns immediately, so a slow or failing Slack never delays
an order. One daemon worker delivers queued messages in order, making up to 3 attempts on network
errors, HTTP 5xx and 429 (honouring Retry-After). Failures are logged to stderr and never raised.

The webhook URL is the SLACK_WEBHOOK Windows environment variable, read through config.py (blank =
notifications off, with a one-time warning). The name/icon settings come from the environment, else from
.env, and are re-read for every message, so edits to .env take effect without a restart:

    SLACK_BOT_NAME    name shown on messages ("username")
    SLACK_ICON_URL    image URL for the avatar ("icon_url"); wins over SLACK_ICON_EMOJI
    SLACK_ICON_EMOJI  emoji avatar, e.g. :ghost: ("icon_emoji"); colons are added if missing

Slack only honours username/icon overrides on legacy "Incoming WebHooks" integration URLs. Webhooks
created by a Slack app always post as that app - change its name and icon in the app's settings instead.

Run `python -m app.services.notify_slack "hello"` to send a test message; it prints the exact JSON payload it sends.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time

import requests

from app.services.tasty_trading import ENV_FILE, parse_env_file

MAX_ATTEMPTS = 3
BACKOFF_SECONDS = 2.0  # 2s, then 4s between attempts
TIMEOUT = 10
MAX_TEXT = 3500  # keep messages well under Slack's limits

_queue: queue.Queue = queue.Queue(maxsize=500)
_worker: threading.Thread | None = None
_worker_lock = threading.Lock()
_warned_no_webhook = False


def _setting(name: str) -> str:
    """A setting from the environment, else from .env ('' when unset)."""
    value = os.environ.get(name, "").strip()
    if not value and ENV_FILE.is_file():
        value = parse_env_file(ENV_FILE).get(name, "").strip()
    return value


def webhook_url() -> str:
    """SLACK_WEBHOOK from config.py ('' when not set)."""
    import config  # imported on first use so a missing variable can't break trade_control's CLI
    return (config.SLACK_WEBHOOK or "").strip()


def identity() -> dict[str, str]:
    """The bot name and icon overrides from SLACK_BOT_NAME / SLACK_ICON_URL / SLACK_ICON_EMOJI.

    icon_url wins over icon_emoji; with neither set there is no icon override.
    """
    out = {}
    name = _setting("SLACK_BOT_NAME")
    if name:
        out["username"] = name
    icon_url = _setting("SLACK_ICON_URL")
    emoji = _setting("SLACK_ICON_EMOJI")
    if icon_url:
        out["icon_url"] = icon_url
    elif emoji:
        out["icon_emoji"] = f":{emoji.strip(':')}:"
    return out


def build_payload(message: str) -> dict[str, str]:
    """The JSON body for the webhook: the text plus any configured name/icon (unset keys are omitted)."""
    text = str(message)
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT] + " …"
    payload = {"text": text, **identity()}
    return {k: v for k, v in payload.items() if v is not None}


def send_slack(message: str) -> None:
    """Sends Slack message with dynamic bot name + icon.

    Non-blocking (queued for a background thread), safe (never raises), retries up to 3 times,
    and logs errors to stderr.
    """
    try:
        payload = build_payload(message)  # name/icon captured now, as configured when the event happened
        _ensure_worker()
        _queue.put_nowait(payload)
    except queue.Full:
        _log("queue full - dropping message")
    except Exception as exc:  # a notification problem must never break trading code
        _log(f"could not queue message: {exc}")


def flush(timeout: float = 10.0) -> bool:
    """Wait up to `timeout` seconds for queued messages to be delivered. True if the queue drained."""
    deadline = time.monotonic() + timeout
    while _queue.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(0.05)
    return not _queue.unfinished_tasks


def _ensure_worker() -> None:
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_run, name="slack-notifier", daemon=True)
            _worker.start()


def _run() -> None:
    session = requests.Session()
    while True:
        payload = _queue.get()
        try:
            _deliver(session, payload)
        except Exception as exc:
            _log(f"unexpected error: {exc}")
        finally:
            _queue.task_done()


def _deliver(session: requests.Session, payload: dict) -> None:
    global _warned_no_webhook
    url = webhook_url()
    if not url:
        if not _warned_no_webhook:
            _log("SLACK_WEBHOOK environment variable is not set - notifications are disabled")
            _warned_no_webhook = True
        return
    _warned_no_webhook = False

    for attempt in range(1, MAX_ATTEMPTS + 1):
        delay = BACKOFF_SECONDS * 2 ** (attempt - 1)
        try:
            r = session.post(url, json=payload, timeout=TIMEOUT)
            if r.ok:
                return
            if r.status_code == 429:
                delay = max(delay, float(r.headers.get("Retry-After") or 0))
            elif r.status_code < 500:
                # 4xx other than 429 won't succeed on retry (bad URL, revoked webhook, bad payload).
                _log(f"Slack rejected the message (HTTP {r.status_code}): {r.text[:200]}")
                return
            problem = f"HTTP {r.status_code}"
        except requests.RequestException as exc:
            problem = type(exc).__name__
        if attempt == MAX_ATTEMPTS:
            _log(f"giving up after {MAX_ATTEMPTS} attempts ({problem}): {payload.get('text', '')[:80]}")
            return
        time.sleep(delay)


def _log(msg: str) -> None:
    line = f"[slack] {msg}\n"
    try:
        sys.stderr.write(line)
    except UnicodeEncodeError:  # e.g. an emoji on a Windows cp1252 console
        sys.stderr.write(line.encode("ascii", "backslashreplace").decode("ascii"))


if __name__ == "__main__":
    if not webhook_url():
        sys.exit("SLACK_WEBHOOK is not set - add it as a Windows environment variable first.")
    msg = " ".join(sys.argv[1:]) or "Test message from the options dashboard"
    print("payload:", json.dumps(build_payload(msg), ensure_ascii=True))
    send_slack(msg)
    print("done - check Slack (any delivery error is printed above)" if flush(60) else "still sending after 60s")
