"""Framework storage: a SQLite file (framework.db, next to the portal's other *.db files) holding orders,
executions, trades, open positions, signals, metrics, configuration snapshots and events.

Every write is also mirrored to the portal's MySQL trade database when it is configured (tradebot_db: the same
background writer, retry file and migrations - see sql/005_framework.sql), so the dashboards and analysis views
get the framework's data too. Mirroring never blocks or breaks trading.

The orders table's client_id is unique: an idempotency key that survives restarts (duplicate order prevention).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, started_at REAL, ended_at REAL, mode TEXT, config_hash TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS configurations (
    hash TEXT PRIMARY KEY, created_at REAL, name TEXT, kind TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY, client_id TEXT UNIQUE, strategy TEXT, symbol TEXT, side TEXT, qty INTEGER,
    type TEXT, intent TEXT, limit_price REAL, stop_price REAL, status TEXT, filled_qty INTEGER,
    avg_fill_price REAL, broker_order_id TEXT, reason TEXT, reject_reason TEXT, created_at REAL, updated_at REAL,
    mode TEXT, body TEXT);
CREATE INDEX IF NOT EXISTS ix_orders_strategy ON orders (strategy, created_at);
CREATE TABLE IF NOT EXISTS executions (
    id TEXT PRIMARY KEY, order_id TEXT, strategy TEXT, symbol TEXT, side TEXT, qty INTEGER, price REAL,
    commission REAL, slippage REAL, intent TEXT, ts REAL, mode TEXT);
CREATE INDEX IF NOT EXISTS ix_executions_order ON executions (order_id);
CREATE TABLE IF NOT EXISTS trades (
    id TEXT PRIMARY KEY, strategy TEXT, symbol TEXT, side TEXT, qty INTEGER, entry_ts REAL, entry_price REAL,
    exit_ts REAL, exit_price REAL, pnl REAL, commission REAL, r_multiple REAL, bars_held INTEGER,
    entry_reason TEXT, exit_reason TEXT, mae REAL, mfe REAL, mode TEXT);
CREATE INDEX IF NOT EXISTS ix_trades_strategy ON trades (strategy, exit_ts);
CREATE TABLE IF NOT EXISTS positions (
    strategy TEXT, symbol TEXT, body TEXT, updated_at REAL, mode TEXT, PRIMARY KEY (strategy, symbol));
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, strategy TEXT, ts REAL, body TEXT);
CREATE TABLE IF NOT EXISTS metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL, kind TEXT, name TEXT, config_hash TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, strategy TEXT, level TEXT, message TEXT);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
"""


class Store:
    def __init__(self, path, mode: str = "paper", mirror=None, clock=time.time):
        self.path = Path(path)
        self.mode = mode
        self._mirror = mirror
        self._clock = clock
        self._lock = threading.Lock()
        with closing(self._db()) as conn:
            conn.executescript(SCHEMA)
            conn.commit()

    def _db(self):
        conn = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _write(self, sql: str, params=(), kind: str | None = None, data: dict | None = None):
        with self._lock, closing(self._db()) as conn:
            cur = conn.execute(sql, params)
            conn.commit()
            rowid = cur.lastrowid
        if self._mirror and kind:
            try:
                self._mirror(kind, {**(data or {}), "mode": self.mode})
            except Exception:
                pass
        return rowid

    def _rows(self, sql: str, params=()) -> list[dict]:
        with closing(self._db()) as conn:
            return [dict(r) for r in conn.execute(sql, params)]

    # ---------------- writes ----------------
    def save_config(self, name: str, kind: str, body: dict, config_hash: str) -> None:
        self._write("INSERT OR IGNORE INTO configurations (hash, created_at, name, kind, body) VALUES (?,?,?,?,?)",
                    (config_hash, self._clock(), name, kind, json.dumps(body, default=str)), "config",
                    {"hash": config_hash, "name": name, "kind": kind, "body": body})

    def start_run(self, run_id: str, mode: str, config_hash: str, note: str = "") -> None:
        self._write("INSERT OR REPLACE INTO runs (id, started_at, mode, config_hash, note) VALUES (?,?,?,?,?)",
                    (run_id, self._clock(), mode, config_hash, note))

    def end_run(self, run_id: str) -> None:
        self._write("UPDATE runs SET ended_at=? WHERE id=?", (self._clock(), run_id))

    def save_order(self, order) -> None:
        d = order.to_dict()
        self._write("""INSERT INTO orders (id, client_id, strategy, symbol, side, qty, type, intent, limit_price,
                stop_price, status, filled_qty, avg_fill_price, broker_order_id, reason, reject_reason, created_at,
                updated_at, mode, body) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET status=excluded.status, filled_qty=excluded.filled_qty,
                avg_fill_price=excluded.avg_fill_price, broker_order_id=excluded.broker_order_id,
                reject_reason=excluded.reject_reason, updated_at=excluded.updated_at, body=excluded.body""",
                    (d["id"], d["client_id"], d["strategy"], d["symbol"], d["side"], d["qty"], d["type"],
                     d["intent"], d["limit_price"], d["stop_price"], d["status"], d["filled_qty"],
                     d["avg_fill_price"], d["broker_order_id"], d["reason"], d["reject_reason"], d["created_ts"],
                     d["updated_ts"], self.mode, json.dumps(d, default=str)), "order", d)

    def save_fill(self, fill) -> None:
        d = fill.to_dict()
        self._write("""INSERT OR IGNORE INTO executions (id, order_id, strategy, symbol, side, qty, price, commission,
                slippage, intent, ts, mode) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (d["id"], d["order_id"], d["strategy"], d["symbol"], d["side"], d["qty"], d["price"],
                     d["commission"], d["slippage"], d["intent"], d["ts"], self.mode), "execution", d)

    def save_trade(self, trade) -> None:
        d = trade.to_dict()
        self._write("""INSERT OR IGNORE INTO trades (id, strategy, symbol, side, qty, entry_ts, entry_price, exit_ts,
                exit_price, pnl, commission, r_multiple, bars_held, entry_reason, exit_reason, mae, mfe, mode)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (d["id"], d["strategy"], d["symbol"], d["side"], d["qty"], d["entry_ts"], d["entry_price"],
                     d["exit_ts"], d["exit_price"], d["pnl"], d["commission"], d["r_multiple"], d["bars_held"],
                     d["entry_reason"], d["exit_reason"], d["mae"], d["mfe"], self.mode), "trade", d)

    def save_position(self, pos) -> None:
        self._write("INSERT OR REPLACE INTO positions (strategy, symbol, body, updated_at, mode) VALUES (?,?,?,?,?)",
                    (pos.strategy, pos.symbol, json.dumps(pos.to_dict(), default=str), self._clock(), self.mode))

    def delete_position(self, strategy: str, symbol: str) -> None:
        self._write("DELETE FROM positions WHERE strategy=? AND symbol=?", (strategy, symbol))

    def save_signal(self, strategy: str, decision: dict) -> None:
        self._write("INSERT INTO signals (strategy, ts, body) VALUES (?,?,?)",
                    (strategy, decision.get("ts"), json.dumps(decision, default=str)))
        self._write("DELETE FROM signals WHERE id <= (SELECT MAX(id) - 5000 FROM signals)")

    def save_metrics(self, kind: str, name: str, config_hash: str, body: dict) -> int:
        return self._write("INSERT INTO metrics (created_at, kind, name, config_hash, body) VALUES (?,?,?,?,?)",
                           (self._clock(), kind, name, config_hash, json.dumps(body, default=str)), "metrics",
                           {"kind": kind, "name": name, "config_hash": config_hash, "body": body})

    def log_event(self, strategy: str, level: str, message: str) -> None:
        self._write("INSERT INTO events (ts, strategy, level, message) VALUES (?,?,?,?)",
                    (self._clock(), strategy, level, message))
        self._write("DELETE FROM events WHERE id <= (SELECT MAX(id) - 5000 FROM events)")

    def set_state(self, key: str, value) -> None:
        self._write("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)", (key, json.dumps(value, default=str)))

    # ---------------- reads ----------------
    def has_client_id(self, client_id: str) -> bool:
        return bool(self._rows("SELECT 1 FROM orders WHERE client_id=? LIMIT 1", (client_id,)))

    def get_state(self, key: str, default=None):
        rows = self._rows("SELECT value FROM state WHERE key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def open_positions(self, mode: str | None = None) -> list[dict]:
        rows = self._rows("SELECT body FROM positions WHERE mode=?", (mode or self.mode,))
        return [json.loads(r["body"]) for r in rows]

    def open_orders(self, strategy: str, mode: str | None = None) -> list[dict]:
        """Orders of a strategy still new / working / partially filled (restored after a restart)."""
        rows = self._rows("SELECT body FROM orders WHERE strategy=? AND mode=? AND status IN "
                          "('new','working','partial') ORDER BY created_at", (strategy, mode or self.mode))
        return [json.loads(r["body"]) for r in rows]

    def trades(self, strategy: str | None = None, limit: int = 200) -> list[dict]:
        if strategy:
            return self._rows("SELECT * FROM trades WHERE strategy=? ORDER BY exit_ts DESC LIMIT ?", (strategy, limit))
        return self._rows("SELECT * FROM trades ORDER BY exit_ts DESC LIMIT ?", (limit,))

    def orders(self, limit: int = 200) -> list[dict]:
        return self._rows("SELECT * FROM orders ORDER BY created_at DESC LIMIT ?", (limit,))

    def executions(self, limit: int = 200) -> list[dict]:
        return self._rows("SELECT * FROM executions ORDER BY ts DESC LIMIT ?", (limit,))

    def events(self, limit: int = 100, strategy: str | None = None) -> list[dict]:
        if strategy:
            return self._rows("SELECT * FROM events WHERE strategy=? ORDER BY id DESC LIMIT ?", (strategy, limit))
        return self._rows("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))

    def metrics(self, kind: str | None = None, limit: int = 50) -> list[dict]:
        sql = "SELECT id, created_at, kind, name, config_hash, body FROM metrics"
        rows = self._rows(sql + (" WHERE kind=?" if kind else "") + " ORDER BY id DESC LIMIT ?",
                          ((kind, limit) if kind else (limit,)))
        for r in rows:
            r["body"] = json.loads(r["body"])
        return rows


def mysql_mirror():
    """A mirror function writing to the portal's MySQL database (no-op while MySQL recording is off)."""
    from app.models import tradebot_db
    return tradebot_db.record_framework
