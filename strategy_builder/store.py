"""Trade log for the Strategy Builder (builder.db): positions, fills, events and small state such as the daily lock.

InstanceLock makes sure only one process trades from the database at a time.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path


class Store:
    def __init__(self, db_path: Path, now):
        self.db_path = Path(db_path)
        self._now = now
        with closing(self._db()) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT, direction INTEGER, opened_at TEXT, signals TEXT, mode TEXT,
                    is_live INTEGER DEFAULT 0, status TEXT DEFAULT 'open', state TEXT,
                    max_shares INTEGER, adds INTEGER DEFAULT 0, closed_at TEXT, exit_price REAL,
                    exit_reason TEXT, realized_pnl REAL
                );
                CREATE TABLE IF NOT EXISTS fills (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, trade_id INTEGER, ts TEXT, kind TEXT,
                    action TEXT, shares INTEGER, price REAL, stop REAL, order_id TEXT, source TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, level TEXT, message TEXT
                );
                CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
            """)
            conn.commit()

    def _db(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _ts(self) -> str:
        return self._now().isoformat(timespec="seconds")

    # ---------------- events ----------------
    def log_event(self, level: str, message: str):
        with closing(self._db()) as conn:
            conn.execute("INSERT INTO events (ts, level, message) VALUES (?, ?, ?)", (self._ts(), level, message))
            conn.execute("DELETE FROM events WHERE id <= (SELECT MAX(id) - 500 FROM events)")
            conn.commit()
        line = f"[builder] {level}: {message}"
        try:
            print(line, flush=True)
        except UnicodeEncodeError:  # e.g. an emoji on a Windows cp1252 console
            print(line.encode("ascii", "backslashreplace").decode("ascii"), flush=True)

    def events(self, limit: int = 50) -> list[dict]:
        with closing(self._db()) as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))]

    # ---------------- positions and fills ----------------
    def open_trade(self, pos: dict, signals: str, mode: str, is_live: bool) -> int:
        with closing(self._db()) as conn:
            trade_id = conn.execute(
                "INSERT INTO trades (symbol, direction, opened_at, signals, mode, is_live, state, max_shares) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (pos["symbol"], pos.get("direction", 1), self._ts(), signals, mode, 1 if is_live else 0,
                 json.dumps(pos), pos["shares"])).lastrowid
            conn.commit()
        return trade_id

    def save_position(self, pos: dict):
        state = {k: v for k, v in pos.items() if k not in ("id", "opened_at", "mode", "is_live")}
        with closing(self._db()) as conn:
            conn.execute("UPDATE trades SET state=?, max_shares=MAX(COALESCE(max_shares, 0), ?), adds=? WHERE id=?",
                         (json.dumps(state), pos["shares"], pos["adds"], pos["id"]))
            conn.commit()

    def close_trade(self, pos: dict, exit_price: float, reason: str, realized: float):
        with closing(self._db()) as conn:
            conn.execute("UPDATE trades SET status='closed', closed_at=?, exit_price=?, exit_reason=?, realized_pnl=?, "
                         "adds=? WHERE id=?", (self._ts(), round(exit_price, 4), reason, realized, pos["adds"],
                                               pos["id"]))
            conn.commit()

    def log_trade(self, trade_id, kind, action, shares, price, stop=None, order_id=None, source=None):
        """One fill: kind is entry, add or exit."""
        with closing(self._db()) as conn:
            conn.execute("INSERT INTO fills (trade_id, ts, kind, action, shares, price, stop, order_id, source) "
                         "VALUES (?,?,?,?,?,?,?,?,?)",
                         (trade_id, self._ts(), kind, action, shares, round(price, 4), stop,
                          str(order_id) if order_id else None, source))
            conn.commit()

    def open_positions(self) -> list[dict]:
        with closing(self._db()) as conn:
            rows = conn.execute("SELECT * FROM trades WHERE status='open' ORDER BY id").fetchall()
        out = []
        for r in rows:
            pos = json.loads(r["state"])
            pos.update(id=r["id"], opened_at=r["opened_at"], mode=r["mode"], is_live=bool(r["is_live"]))
            out.append(pos)
        return out

    def fills(self, trade_id) -> list[dict]:
        with closing(self._db()) as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM fills WHERE trade_id=? ORDER BY id", (trade_id,))]

    def closed_trades(self, limit: int = 200) -> list[dict]:
        with closing(self._db()) as conn:
            rows = conn.execute("SELECT id, symbol, direction, opened_at, mode, is_live, status, max_shares, adds, "
                                "closed_at, exit_price, exit_reason, realized_pnl, signals FROM trades "
                                "WHERE status != 'open' ORDER BY id DESC LIMIT ?", (limit,))
            return [dict(r) for r in rows]

    # ---------------- today ----------------
    def today_realized(self) -> float:
        today = self._now().date().isoformat()
        with closing(self._db()) as conn:
            row = conn.execute("SELECT COALESCE(SUM(realized_pnl), 0) FROM trades "
                               "WHERE status != 'open' AND substr(closed_at, 1, 10) = ?", (today,)).fetchone()
        return float(row[0])

    def today_counts(self) -> dict:
        today = self._now().date().isoformat()
        with closing(self._db()) as conn:
            opened = conn.execute("SELECT COUNT(*) FROM trades WHERE substr(opened_at, 1, 10) = ?", (today,)).fetchone()[0]
            losers = conn.execute("SELECT COUNT(*) FROM trades WHERE status != 'open' AND realized_pnl < 0 "
                                  "AND substr(closed_at, 1, 10) = ?", (today,)).fetchone()[0]
        return {"opened": opened, "losers": losers}

    # ---------------- key/value state ----------------
    def get_state(self, key):
        with closing(self._db()) as conn:
            row = conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else None

    def set_state(self, key, value):
        with closing(self._db()) as conn:
            conn.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)", (key, json.dumps(value)))
            conn.commit()


class InstanceLock:
    """An exclusive OS lock on `<database>.lock`, released automatically when the process exits."""

    def __init__(self, db_path: Path):
        self.path = Path(db_path).with_suffix(".lock")
        self._fh = None

    def acquire(self) -> bool:
        if self._fh:
            return True
        fh = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def free(self) -> bool:
        """True when nobody holds the lock (or this process does). Only looks: it is not kept."""
        if self._fh:
            return True
        if not self.acquire():
            return False
        self.release()
        return True

    def release(self):
        if not self._fh:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            self._fh.close()
            self._fh = None
