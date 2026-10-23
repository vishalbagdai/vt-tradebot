"""Trade controls for the dashboard's order ticket: stop, pause/hold (cooldown) and safe-only mode.

TradeControl is a small state machine checked before every order:

    trading_enabled  False after `stoptrade` until `resumetrade`
    cooldown_until   set by `pausetrade_30m` (30 min) / `holdon_2days` (48 h); trades blocked until then
    safe_mode        `tradesafeonly`: only trades with strategy confidence >= SAFE_THRESHOLD are allowed
                     (orders without a confidence score, like manual dashboard orders, are blocked)

State is saved to trade_control_state.json after every change, so a restart doesn't silently lift a stop
or a cooldown. Every change, and the end of a cooldown, is announced on Slack.

Commands reach a running dashboard through commands.json, which CommandWatcher polls every few seconds:

    {"command": "pausetrade_30m"}                                 one command
    [{"command": "stoptrade"}, {"command": "tradesafeonly"}]      several, applied in order

After reading it the watcher renames the file to commands.done.json, so each command runs once, then
posts one Slack acknowledgement per file: which commands were applied (or rejected and why), what each
changed, and the resulting state. From a terminal:

    python -m app.services.trade_control pausetrade_30m      queue a command for the running dashboard
    python -m app.services.trade_control status              show the saved state

SAFE_THRESHOLD (0-1, default 0.8) comes from the environment, else from .env; it is re-read on every check.

Every command (and the automatic end of a cooldown) is recorded in the MySQL trade database with its source
and the resulting state (control_changes, tradebot_db.py).
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from app.paths import PROJECT_ROOT
from app.models import tradebot_db
from app.services.notify_slack import send_slack
from app.services.tasty_trading import ENV_FILE, parse_env_file

HERE = PROJECT_ROOT  # runtime state stays in the project root (see app/paths.py)
STATE_FILE = HERE / "trade_control_state.json"
COMMANDS_FILE = HERE / "commands.json"
DEFAULT_SAFE_THRESHOLD = 0.8


def safe_threshold() -> float:
    """SAFE_THRESHOLD from the environment, else .env, else DEFAULT_SAFE_THRESHOLD."""
    raw = os.environ.get("SAFE_THRESHOLD", "").strip()
    if not raw and ENV_FILE.is_file():
        raw = parse_env_file(ENV_FILE).get("SAFE_THRESHOLD", "").strip()
    try:
        return float(raw) if raw else DEFAULT_SAFE_THRESHOLD
    except ValueError:
        return DEFAULT_SAFE_THRESHOLD


def _local(dt: datetime) -> str:
    return dt.astimezone().strftime("%a %b %d %H:%M")


class TradeControl:
    """Thread-safe trading switch with stop, cooldown and safe-only modes."""

    def __init__(
        self,
        state_file: Path | None = STATE_FILE,
        notify: Callable[[str], None] = send_slack,
        threshold: float | None = None,
        clock: Callable[[], datetime] | None = None,
        read_only: bool = False,
    ):
        self.trading_enabled: bool = True
        self.safe_mode: bool = False
        self.cooldown_until: datetime | None = None
        self._state_file = state_file
        self._notify = notify
        self._threshold = threshold  # None = read SAFE_THRESHOLD on every check
        self._now = clock or (lambda: datetime.now(timezone.utc))
        self._read_only = read_only  # load the saved state but never write it (CLI status)
        self._lock = threading.RLock()
        self._capture = threading.local()  # see collect()
        self._load()

    # ---------------- commands ----------------
    def stop_trade(self) -> None:
        with self._lock:
            self.trading_enabled = False
            self._save()
        self._announce("⛔ Trading STOPPED - every order is blocked until `resumetrade`.")

    def resume_trade(self) -> None:
        """Re-enable trading and clear any cooldown. Safe mode is left as it is."""
        with self._lock:
            had_cooldown = self.cooldown_until is not None
            self.trading_enabled = True
            self.cooldown_until = None
            self._save()
            safe = self.safe_mode
        extra = " (cooldown cleared)" if had_cooldown else ""
        if safe:
            extra += f" · safe mode still ON (confidence ≥ {self.threshold:.2f})"
        self._announce(f"▶️ Trading RESUMED{extra}.")

    def pause(self, minutes: float) -> None:
        self._start_cooldown(timedelta(minutes=minutes), f"{minutes:g} minutes")

    def hold(self, days: float) -> None:
        self._start_cooldown(timedelta(days=days), f"{days:g} day{'s' if days != 1 else ''}")

    def enable_safe_mode(self) -> None:
        with self._lock:
            self.safe_mode = True
            self._save()
        self._announce(f"🛡️ Safe mode ON - only trades with strategy confidence ≥ {self.threshold:.2f} are allowed.")

    def disable_safe_mode(self) -> None:
        with self._lock:
            self.safe_mode = False
            self._save()
        self._announce("🛡️ Safe mode OFF - trades no longer need a confidence score.")

    # ---------------- checks ----------------
    @property
    def threshold(self) -> float:
        return self._threshold if self._threshold is not None else safe_threshold()

    def is_trade_allowed(self, strategy_confidence: float | None) -> bool:
        return self.check(strategy_confidence)[0]

    def check(self, strategy_confidence: float | None) -> tuple[bool, str]:
        """(allowed, reason). The reason explains a block and is '' when the trade is allowed."""
        self.check_cooldown()
        with self._lock:
            if not self.trading_enabled:
                return False, "trading is stopped (send resumetrade)"
            if self.cooldown_until is not None:
                return False, f"cooldown until {_local(self.cooldown_until)}"
            if self.safe_mode:
                t = self.threshold
                if strategy_confidence is None:
                    return False, f"safe mode is on and this order has no strategy confidence (needs >= {t:.2f})"
                if strategy_confidence < t:
                    return False, f"safe mode is on and confidence {strategy_confidence:.2f} is below {t:.2f}"
        return True, ""

    def check_cooldown(self) -> None:
        """End an expired cooldown (announcing it once). Called by every check and by the watcher."""
        with self._lock:
            if self.cooldown_until is None or self._now() < self.cooldown_until:
                return
            self.cooldown_until = None
            self._save()
            enabled = self.trading_enabled
        tradebot_db.record_control_change("cooldown_ended", "auto", True, control=self)
        self._announce("▶️ Cooldown over - trading is allowed again." if enabled
                     else "Cooldown over, but trading is still STOPPED (send `resumetrade`).")

    def status(self) -> dict:
        with self._lock:
            confident_ok, reason = self.check(1.0)
            manual_ok, manual_reason = self.check(None)
            return {
                "trading_enabled": self.trading_enabled,
                "safe_mode": self.safe_mode,
                "safe_threshold": self.threshold,
                "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
                "high_confidence_trades_allowed": confident_ok,
                "manual_orders_allowed": manual_ok,
                "blocked_reason": (reason or manual_reason) or None,
            }

    def state_line(self) -> str:
        """Current state in one line, e.g. 'trading STOPPED · safe mode off · no cooldown'."""
        self.check_cooldown()
        with self._lock:
            trading = "enabled" if self.trading_enabled else "STOPPED"
            safe = f"ON (confidence ≥ {self.threshold:.2f})" if self.safe_mode else "off"
            cooldown = f"cooldown until {_local(self.cooldown_until)}" if self.cooldown_until else "no cooldown"
        return f"trading {trading} · safe mode {safe} · {cooldown}"

    @contextmanager
    def collect(self):
        """Inside this block, messages this thread would send are collected into the yielded list instead."""
        self._capture.msgs = []
        try:
            yield self._capture.msgs
        finally:
            self._capture.msgs = None

    def _announce(self, msg: str) -> None:
        buf = getattr(self._capture, "msgs", None)
        if buf is not None:
            buf.append(msg)
        else:
            self._notify(msg)

    # ---------------- command dispatch ----------------
    def apply_command(self, name: str) -> None:
        """Run one named command; raises ValueError for an unknown name."""
        action = COMMANDS.get((name or "").strip().lower())
        if action is None:
            raise ValueError(f"unknown command {name!r}; valid: {', '.join(COMMANDS)}")
        action(self)

    # ---------------- internals ----------------
    def _start_cooldown(self, length: timedelta, label: str) -> None:
        with self._lock:
            self.cooldown_until = self._now() + length
            self._save()
            until, enabled = self.cooldown_until, self.trading_enabled
        note = "" if enabled else " (trading is also STOPPED until `resumetrade`)"
        self._announce(f"⏸️ Trading paused for {label} - cooldown until {_local(until)}{note}.")

    def _save(self) -> None:
        if self._state_file is None or self._read_only:
            return
        state = {
            "trading_enabled": self.trading_enabled,
            "safe_mode": self.safe_mode,
            "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
        }
        tmp = self._state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(tmp, self._state_file)

    def _load(self) -> None:
        if self._state_file is None or not self._state_file.is_file():
            return
        try:
            state = json.loads(self._state_file.read_text(encoding="utf-8"))
            self.trading_enabled = bool(state.get("trading_enabled", True))
            self.safe_mode = bool(state.get("safe_mode", False))
            cd = state.get("cooldown_until")
            self.cooldown_until = datetime.fromisoformat(cd) if cd else None
        except (OSError, ValueError, TypeError) as exc:
            # Fail closed: an unreadable state file might have held a stop.
            self.trading_enabled = False
            self._notify(f"❗ Could not read {self._state_file.name} ({exc}) - trading STOPPED until `resumetrade`.")


COMMANDS: dict[str, Callable[[TradeControl], None]] = {
    "stoptrade": TradeControl.stop_trade,
    "resumetrade": TradeControl.resume_trade,
    "pausetrade_30m": lambda c: c.pause(30),
    "holdon_2days": lambda c: c.hold(2),
    "tradesafeonly": TradeControl.enable_safe_mode,
    "clearsafety": TradeControl.disable_safe_mode,
}


def parse_commands(raw: str) -> list[str]:
    """Command names from commands.json text: {"command": ...}, a list of those, or {"commands": [...]}."""
    data = json.loads(raw)
    if isinstance(data, dict) and "commands" in data:
        data = data["commands"]
    items = data if isinstance(data, list) else [data]
    names = []
    for item in items:
        name = item.get("command") if isinstance(item, dict) else item
        if not isinstance(name, str):
            raise ValueError(f"expected {{\"command\": \"...\"}}, got {item!r}")
        names.append(name)
    return names


def run_commands(control: TradeControl, names: list[str], source: str) -> str:
    """Apply commands in order and return one acknowledgement: what was applied (or rejected and why),
    what each changed, and the resulting state. Used for commands.json and for commands typed in Slack."""
    applied, rejected = [], []
    with control.collect() as changes:
        for name in names:
            try:
                control.apply_command(name)
                applied.append(name)
                print(f"[trade-control] applied {name} ({source})", flush=True)
                tradebot_db.record_control_change(name, source, True, control=control)
            except ValueError as exc:
                rejected.append(f"❌ Command not applied: `{name}` - {exc}")
                print(f"[trade-control] rejected {name} ({source}): {exc}", flush=True)
                tradebot_db.record_control_change(name, source, False, str(exc), control=control)
        changes = list(changes)
    lines = []
    if applied:
        s = "s" if len(applied) > 1 else ""
        when = datetime.now().strftime("%H:%M:%S")
        lines.append(f"✅ Command{s} received and applied: {', '.join(f'`{n}`' for n in applied)} ({source}, {when})")
    lines += rejected
    lines += changes
    lines.append(f"📋 Now: {control.state_line()}")
    return "\n".join(lines)


class CommandWatcher(threading.Thread):
    """Polls commands.json and applies its commands; also ends expired cooldowns on time."""

    def __init__(self, control: TradeControl, path: Path = COMMANDS_FILE, interval: float = 2.0,
                 notify: Callable[[str], None] = send_slack):
        super().__init__(name="trade-commands", daemon=True)
        self.control, self.path, self.interval, self._notify = control, path, interval, notify
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                self._notify(f"❗ Trade command watcher error: {type(exc).__name__}: {exc}")
            self._stop_event.wait(self.interval)

    def poll_once(self) -> None:
        self.control.check_cooldown()
        if not self.path.is_file():
            return
        try:
            raw = self.path.read_text(encoding="utf-8")
            names = parse_commands(raw)
        except (OSError, ValueError) as exc:
            # Possibly caught mid-write: give the writer a few seconds before rejecting the file.
            if time.time() - self._mtime() < 5:
                return
            os.replace(self.path, self.path.with_name("commands.rejected.json"))
            self._notify(f"❌ Command file rejected ({self.path.name}): {exc}. "
                         f"Expected {{\"command\": \"pausetrade_30m\"}}.\n📋 Now: {self.control.state_line()}")
            return
        # Rename before applying so a command can never run twice.
        os.replace(self.path, self.path.with_name("commands.done.json"))
        source = f"{self.path.name} via CLI" if _queued_by_cli(raw) else self.path.name
        self._notify(run_commands(self.control, names, source=source))

    def _mtime(self) -> float:
        try:
            return self.path.stat().st_mtime
        except OSError:
            return 0.0


def _queued_by_cli(raw: str) -> bool:
    """True when commands.json was written by `python -m app.services.trade_control <command>` (queue_command)."""
    try:
        data = json.loads(raw)
    except ValueError:
        return False
    items = data if isinstance(data, list) else [data]
    return any(isinstance(i, dict) and i.get("source") == "cli" for i in items)


def queue_command(name: str, path: Path = COMMANDS_FILE) -> list[str]:
    """Add a command to commands.json (keeping any not yet picked up) and return the pending list."""
    if name not in COMMANDS:
        raise ValueError(f"unknown command {name!r}; valid: {', '.join(COMMANDS)}")
    pending: list[str] = []
    if path.is_file():
        try:
            pending = parse_commands(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pending = []
    pending.append(name)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps([{"command": n, "source": "cli"} for n in pending], indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return pending


def main(argv: list[str]) -> int:
    usage = f"usage: python -m app.services.trade_control {{{'|'.join([*COMMANDS, 'status'])}}}"
    if len(argv) != 1:
        print(usage)
        return 2
    name = argv[0].strip().lower()
    if name == "status":
        control = TradeControl(notify=lambda msg: None, read_only=True)
        print(json.dumps(control.status(), indent=2))
        return 0
    try:
        pending = queue_command(name)
    except ValueError as exc:
        print(f"{exc}\n{usage}")
        return 2
    print(f"Queued {name} in {COMMANDS_FILE.name} (pending: {', '.join(pending)}).")
    print("The running dashboard applies it within a few seconds; if it isn't running, it applies on the next start.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
