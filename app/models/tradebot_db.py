"""MySQL trade database: records every scan, trade, order, setting and control change for analysis.

spx_condor.db (SQLite) stays the strategy's working state. MySQL is an append-mostly copy built for
dashboards (tables and views in sql/, documented in sql/README.md). Every row about a trade, order, scan
or setting has mode 'paper' or 'live': 'live' only when real orders were sent (SPX_LIVE on and
DRY_RUN=false); Tastytrade dry-run validations are 'paper'.

A database problem must never block or delay trading, so:

  * record_*() only queues the write and returns at once; one background thread (mysql-writer) does all
    MySQL work, and every record_*() swallows its own errors.
  * A write that fails because MySQL is unreachable is appended to mysql_pending.jsonl, and later writes
    queue behind it so their order is kept. The file is retried every RETRY_SECONDS and survives restarts.
    A write MySQL rejects outright (a data problem) is moved to mysql_failed.jsonl so it can't block the rest.
  * Problems go to Slack (notify_slack.send_slack) at most once every ALERT_SECONDS.
  * Rows carry client-generated uids, so replaying a write never duplicates it. Trade and event uids are
    derived from their spx_condor.db ids, which also makes import_sqlite_to_mysql.py safe to re-run.

Schema: migration files sql/NNN_name.sql run in order at startup and are tracked in schema_migrations.
Never edit one that has been applied; add the next number.

Connection: the .env file next to this module - MYSQL_HOST (localhost), MYSQL_PORT (3306), MYSQL_USER,
MYSQL_PASSWORD, MYSQL_DATABASE (tradebot). An environment variable of the same name overrides .env.
Blank MYSQL_USER = recording off. The
database is created when missing. Needs PyMySQL (pip install -r requirements.txt).

    init() / shutdown()            start / stop the writer (main.py does this)
    status() / status_line()       connection state and number of writes waiting
    python -m app.models.tradebot_db status   connect, apply migrations and print row counts
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import os
import platform
import queue
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from app.paths import PROJECT_ROOT

HERE = PROJECT_ROOT  # runtime state stays in the project root (see app/paths.py)
SQL_DIR = HERE / "sql"
PENDING_FILE = HERE / "mysql_pending.jsonl"
FAILED_FILE = HERE / "mysql_failed.jsonl"
STRATEGY_CODE = "spx_condor"
STRATEGY_SCRIPT = HERE / "app" / "services" / "spx_condor.py"
ET = ZoneInfo("America/New_York")
NAMESPACE = uuid.UUID("6f1c5e0a-3b7d-4c2a-9e81-5d4f2a7b9c03")  # fixed: stable uids for replayed writes

RETRY_SECONDS = 30       # retry mysql_pending.jsonl this often while MySQL is down
ALERT_SECONDS = 600      # at most one Slack alert per 10 minutes
CONNECT_TIMEOUT = 5
QUEUE_MAX = 10000        # in-memory writes; beyond this they go straight to the pending file
MARK_SECONDS = 60        # at most one position_marks row per trade per minute (plus every change)
MULT = 100
# Operational switches: recorded as `mode` on each row and in settings_changes, not part of a version.
UNVERSIONED_SETTINGS = ("SPX_ENGINE_ENABLED", "SPX_LIVE")
# Paths relative to the project root; recorded in app_runs.scripts_json by file name.
RUN_SCRIPTS = ("main.py", "config.py", "app/runtime.py", "app/routes/common.py", "app/routes/pages.py",
               "app/routes/market.py", "app/routes/tasty.py", "app/routes/spx.py", "app/routes/momentum.py",
               "app/routes/builder.py", "app/services/spx_condor.py", "app/services/spx_settings.py",
               "app/models/tradebot_db.py", "app/services/trade_control.py", "app/services/tasty_trading.py",
               "app/services/notify_slack.py", "app/services/slack_commands.py", "app/services/spx_options_data.py",
               "app/services/api_usage.py")
LEGS = ("cs", "cl", "ps", "pl")
LEG_ROLES = {"cs": "short_call", "cl": "long_call", "ps": "short_put", "pl": "long_put"}
LEG_STRIKES = {"cs": "kc_s", "cl": "kc_l", "ps": "kp_s", "pl": "kp_l"}
OPEN_ACTIONS = {"cs": "Sell to Open", "cl": "Buy to Open", "ps": "Sell to Open", "pl": "Buy to Open"}
CLOSE_ACTIONS = {"cs": "Buy to Close", "cl": "Sell to Close", "ps": "Buy to Close", "pl": "Sell to Close"}
EXIT_REASONS = ("profit_target", "stop_loss", "time_exit", "manual", "expired")
_SECRET_KEY = re.compile(r"token|password|passwd|secret|authorization|api[_-]?key", re.I)
_CONDOR_REF = re.compile(r"condor #(\d+)")
_DB_NAME = re.compile(r"^[A-Za-z0-9_]+$")

_writer: _Writer | None = None
_target = ""
_disabled_reason = "not started"
_run_uid: str | None = None
_mode_provider = None
_lock = threading.Lock()
_versions_sent: set[str] = set()
_marks: dict[str, dict] = {}
_order_seen: dict[str, tuple] = {}
_sources: dict[str, str] = {}
_file_hashes: dict[str, str] = {}
_git: tuple | None = None


# ---------------- small helpers ----------------
def new_uid() -> str:
    return str(uuid.uuid4())


def stable_uid(*parts) -> str:
    """The same parts always give the same uid (used to make replays and re-imports idempotent)."""
    return str(uuid.uuid5(NAMESPACE, "/".join(str(p) for p in parts)))


def num(x, places: int = 4):
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return round(f, places) if math.isfinite(f) else None


def _dt(value=None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value if value.tzinfo else value.astimezone()  # naive = this machine's local time


def utc_text(value=None) -> str:
    """A time as UTC text for DATETIME(6)."""
    return _dt(value).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def et_date(value=None) -> str:
    """The US/Eastern calendar date of a time (trade_date_et)."""
    return _dt(value).astimezone(ET).date().isoformat()


def scrub(obj):
    """Copy of obj with any token/password/secret-like key redacted - nothing secret reaches MySQL."""
    if isinstance(obj, dict):
        return {k: "[redacted]" if _SECRET_KEY.search(str(k)) else scrub(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [scrub(v) for v in obj]
    return obj


def _json(obj):
    return None if obj is None else json.dumps(scrub(obj), default=str)


def _occ(symbol) -> str:
    from app.services.tasty_trading import to_occ
    try:
        return to_occ(symbol)
    except ValueError:
        return str(symbol or "")


def mode_of(md) -> str:
    """'live' or 'paper' from an engine mode dict ({"real": ...}), a bool, or a mode string."""
    if isinstance(md, dict):
        return "live" if md.get("real") else "paper"
    if isinstance(md, str):
        return "live" if md.lower() == "live" else "paper"
    return "live" if md else "paper"


def current_mode() -> str:
    """Mode now, from the provider the dashboard registers (paper when unknown)."""
    try:
        return mode_of(_mode_provider()) if _mode_provider else "paper"
    except Exception:
        return "paper"


def set_mode_provider(fn) -> None:
    """fn() -> the engine's mode dict; used for rows that have no trade of their own (settings, events)."""
    global _mode_provider
    _mode_provider = fn


def regime_code(label=None, vix=None, settings=None):
    """'calm', 'nervous' or 'neutral' from the VIX level and settings, else from a regime label."""
    if vix is not None and settings:
        if vix < settings["SPX_VIX_LOW"]:
            return "calm"
        return "nervous" if vix > settings["SPX_VIX_HIGH"] else "neutral"
    text = (label or "").lower()
    return "calm" if text.startswith("calm") else "nervous" if text.startswith("nervous") else None


def file_hash(path: Path) -> str | None:
    """sha256 of a file, cached for the life of the process (= the code that is running)."""
    key = str(path)
    if key not in _file_hashes:
        try:
            _file_hashes[key] = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError:
            return None
    return _file_hashes[key]


def git_info() -> tuple:
    """(commit, dirty) of the project's git checkout, or (None, None)."""
    global _git
    if _git is None:
        try:
            run = functools.partial(subprocess.run, cwd=HERE, capture_output=True, text=True, timeout=5)
            head = run(["git", "rev-parse", "HEAD"])
            dirty = run(["git", "status", "--porcelain", "--untracked-files=no"])
            _git = (head.stdout.strip() or None, bool(dirty.stdout.strip())) if head.returncode == 0 else (None, None)
        except (OSError, subprocess.SubprocessError):
            _git = (None, None)
    return _git


def _log(msg: str) -> None:
    line = f"[mysql] {msg}\n"
    try:
        sys.stderr.write(line)
    except UnicodeEncodeError:
        sys.stderr.write(line.encode("ascii", "backslashreplace").decode("ascii"))


# ---------------- connection ----------------
def _setting(name: str, default: str = "") -> str:
    """A MySQL setting from .env; an environment variable of the same name wins (used by the tests)."""
    from app.services.tasty_trading import ENV_FILE, parse_env_file
    value = os.environ.get(name)
    if value is None and ENV_FILE.is_file():
        value = parse_env_file(ENV_FILE).get(name)
    return (value or "").strip() or default


def connection_settings(database: str | None = None) -> dict:
    """MySQL settings from .env (MYSQL_HOST, MYSQL_PORT, MYSQL_USER, MYSQL_PASSWORD, MYSQL_DATABASE), read
    fresh on every call. The password is never logged."""
    return {"host": _setting("MYSQL_HOST", "localhost"), "port": int(_setting("MYSQL_PORT", "3306")),
            "user": _setting("MYSQL_USER"), "password": _setting("MYSQL_PASSWORD"),
            "database": database or _setting("MYSQL_DATABASE", "tradebot")}


def describe_target(settings: dict) -> str:
    return f"{settings['database']}@{settings['host']}:{settings['port']}"


def connect(settings: dict | None = None):
    """A PyMySQL connection (UTC session time zone), creating the database if it doesn't exist yet."""
    import pymysql
    settings = settings or connection_settings()
    db = settings["database"]
    if not _DB_NAME.match(db):
        raise ValueError(f"MYSQL_DATABASE {db!r} may only contain letters, digits and _")
    kw = dict(host=settings["host"], port=settings["port"], user=settings["user"], password=settings["password"],
              charset="utf8mb4", connect_timeout=CONNECT_TIMEOUT, read_timeout=30, write_timeout=30,
              autocommit=False, init_command="SET time_zone = '+00:00'")
    try:
        return pymysql.connect(database=db, **kw)
    except pymysql.err.OperationalError as exc:
        if exc.args[0] != 1049:  # 1049 = unknown database
            raise
    conn = pymysql.connect(**kw)
    with conn.cursor() as cur:
        cur.execute(f"CREATE DATABASE IF NOT EXISTS `{db}` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci")
    conn.select_db(db)
    return conn


def _close(conn) -> None:
    try:
        conn.close()
    except Exception:
        pass


class ConnectionPool:
    """A few reusable connections. Each is pinged before reuse and replaced when dead, so a restarted server
    is picked up."""

    def __init__(self, connect_fn, size: int = 2):
        self._connect, self._size = connect_fn, size
        self._idle: list = []
        self._lock = threading.Lock()

    @contextmanager
    def connection(self):
        with self._lock:
            conn = self._idle.pop() if self._idle else None
        if conn is not None:
            try:
                conn.ping(reconnect=False)
            except Exception:
                _close(conn)
                conn = None
        if conn is None:
            conn = self._connect()
        try:
            yield conn
        except BaseException:
            _close(conn)
            raise
        with self._lock:
            if len(self._idle) < self._size:
                self._idle.append(conn)
                conn = None
        if conn is not None:
            _close(conn)

    def close_all(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for conn in idle:
            _close(conn)


class MigrationError(RuntimeError):
    """The schema could not be brought up to date. Treated like an outage: writes wait in the pending file."""


# Server errors worth retrying: connection limits, access/grants (fixable without losing data), unknown
# database, shutdown, network/packet errors, lock wait and deadlock, read-only server, query timeout.
TRANSIENT_CODES = {1040, 1042, 1043, 1044, 1045, 1049, 1053, 1080, 1142, 1143, 1152, 1153, 1154, 1155, 1156, 1157,
                   1158, 1159, 1160, 1161, 1203, 1205, 1213, 1226, 1290, 1836, 1927, 3024, 4031}


def is_transient(exc: BaseException) -> bool:
    """True when retrying later can succeed (server down, network, lock timeout, schema not ready). A write
    that fails any other way (bad SQL or data - PyMySQL reports many as OperationalError) is not retried,
    so it can't hold up the writes behind it."""
    if isinstance(exc, (MigrationError, OSError, ConnectionError, TimeoutError)):
        return True
    try:
        import pymysql
    except ImportError:
        return False
    if isinstance(exc, pymysql.err.InterfaceError):
        return True
    if isinstance(exc, pymysql.err.OperationalError):
        code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
        return code is None or code >= 2000 or code in TRANSIENT_CODES  # 2000-2999 = client/connection errors
    return False


# ---------------- migrations ----------------
def split_sql(text: str) -> list[str]:
    """Statements of a migration file: split on ';' outside quotes, with -- and # comments removed."""
    out, buf, quote, i = [], [], None, 0
    while i < len(text):
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote != "`" and i + 1 < len(text):
                buf.append(text[i + 1])
                i += 1
            elif ch == quote:
                quote = None
        elif ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
        elif ch == "#" or (text.startswith("--", i) and (i + 2 >= len(text) or text[i + 2] in " \t\r\n")):
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        elif ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
        else:
            buf.append(ch)
        i += 1
    stmt = "".join(buf).strip()
    if stmt:
        out.append(stmt)
    return out


def migration_files(sql_dir: Path = SQL_DIR) -> list[tuple[int, str, Path]]:
    files = []
    for path in sorted(Path(sql_dir).glob("*.sql")):
        m = re.match(r"^(\d+)_.+\.sql$", path.name)
        if m:
            files.append((int(m.group(1)), path.name, path))
    return sorted(files)


def run_migrations(conn, sql_dir: Path = SQL_DIR, log=_log) -> list[int]:
    """Apply every sql/NNN_*.sql not yet in schema_migrations, in order. Returns the versions applied."""
    applied_now = []
    with conn.cursor() as cur:
        cur.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
                version INT NOT NULL,
                name VARCHAR(255) NOT NULL,
                checksum CHAR(64) NOT NULL,
                applied_at DATETIME(6) NOT NULL,
                UNIQUE KEY uq_schema_migrations_version (version)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci""")
        cur.execute("SELECT GET_LOCK('tradebot_migrations', 30)")  # dashboard and import script may race
        try:
            cur.execute("SELECT version, checksum FROM schema_migrations")
            applied = {int(v): c for v, c in cur.fetchall()}
            for version, name, path in migration_files(sql_dir):
                text = path.read_text(encoding="utf-8")
                checksum = hashlib.sha256(text.encode("utf-8")).hexdigest()
                if version in applied:
                    if applied[version] != checksum:
                        log(f"warning: {name} changed after it was applied - add a new migration instead")
                    continue
                for stmt in split_sql(text):
                    cur.execute(stmt)
                cur.execute("INSERT INTO schema_migrations (version, name, checksum, applied_at) "
                            "VALUES (%s, %s, %s, UTC_TIMESTAMP(6))", (version, name, checksum))
                conn.commit()
                applied_now.append(version)
                log(f"applied migration {name}")
        finally:
            cur.execute("SELECT RELEASE_LOCK('tradebot_migrations')")
    return applied_now


# ---------------- writes (run on the writer thread) ----------------
_PARAM = re.compile(r"%\((\w+)\)s")


def _exec(cur, sql: str, params: dict):
    """Execute with only the placeholders the statement uses (PyMySQL refuses nested dicts and lists)."""
    return cur.execute(sql, {k: params.get(k) for k in set(_PARAM.findall(sql))})

STRATEGY = "(SELECT id FROM strategies WHERE code = %(strategy)s)"
VERSION = "(SELECT id FROM strategy_versions WHERE uid = %(version)s)"
RUN = "(SELECT id FROM app_runs WHERE uid = %(run)s)"
SCAN = "(SELECT id FROM scans WHERE uid = %(scan)s)"
TRADE = "(SELECT id FROM trades WHERE uid = %(trade)s)"


def _cols(names: str) -> tuple[str, str]:
    """('a, b', '%(a)s, %(b)s') for a comma-separated column list."""
    cols = [c.strip() for c in names.split(",") if c.strip()]
    return ", ".join(cols), ", ".join(f"%({c})s" for c in cols)


def _w_run_start(cur, p):
    cols, vals = _cols("uid, started_at, app, host, pid, python_version, git_commit, git_dirty, scripts_json, mode, "
                       "dry_run, tasty_env, tasty_configured, spx_live, spx_engine_enabled, account_number")
    _exec(cur, f"INSERT INTO app_runs ({cols}) VALUES ({vals}) ON DUPLICATE KEY UPDATE id = id", p)


def _w_run_end(cur, p):
    _exec(cur, "UPDATE app_runs SET stopped_at = %(at)s, stop_reason = %(reason)s WHERE uid = %(uid)s", p)


def _w_version(cur, p):
    _exec(cur, """INSERT INTO strategy_versions (uid, strategy_id, version_no, first_seen_at, settings_json,
            settings_hash, code_file, code_hash, git_commit, git_dirty, label)
        SELECT %(uid)s, s.id,
               COALESCE((SELECT MAX(v.version_no) FROM strategy_versions v WHERE v.strategy_id = s.id), 0) + 1,
               %(at)s, %(settings_json)s, %(settings_hash)s, %(code_file)s, %(code_hash)s, %(git_commit)s,
               %(git_dirty)s, %(label)s
        FROM strategies s WHERE s.code = %(strategy)s
        ON DUPLICATE KEY UPDATE strategy_versions.id = strategy_versions.id""", p)


def _w_settings(cur, p):
    for row in p["rows"]:
        _exec(cur, f"""INSERT INTO settings_changes (uid, strategy_id, version_id, app_run_id, changed_at, trade_date_et,
                change_type, source, mode, setting_key, old_value, new_value)
            VALUES (%(uid)s, {STRATEGY}, {VERSION}, {RUN}, %(changed_at)s, %(trade_date_et)s, %(change_type)s,
                %(source)s, %(mode)s, %(key)s, %(old)s, %(new)s)
            ON DUPLICATE KEY UPDATE id = id""", {**p, **row})


def _w_scan(cur, p):
    _exec(cur, f"""INSERT INTO scans (uid, strategy_id, version_id, app_run_id, scanned_at, trade_date_et, scan_type,
            mode, mode_label, outcome, decision, first_failed_check, checks_passed, checks_failed, spx_spot, vix,
            vix_regime, regime_label, pct_b, iv_used, expiry, dte)
        VALUES (%(uid)s, {STRATEGY}, {VERSION}, {RUN}, %(scanned_at)s, %(trade_date_et)s, %(scan_type)s, %(mode)s,
            %(mode_label)s, %(outcome)s, %(decision)s, %(first_failed_check)s, %(checks_passed)s, %(checks_failed)s,
            %(spx_spot)s, %(vix)s, %(vix_regime)s, %(regime_label)s, %(pct_b)s, %(iv_used)s, %(expiry)s, %(dte)s)
        ON DUPLICATE KEY UPDATE outcome = %(outcome)s, decision = %(decision)s,
            first_failed_check = %(first_failed_check)s, checks_passed = %(checks_passed)s,
            checks_failed = %(checks_failed)s""", p)
    for check in p["checks"]:
        _exec(cur, """INSERT INTO scan_checks (scan_id, mode, seq, check_name, passed, detail)
            SELECT id, mode, %(seq)s, %(name)s, %(passed)s, %(detail)s FROM scans WHERE uid = %(scan)s
            ON DUPLICATE KEY UPDATE scan_checks.passed = %(passed)s, scan_checks.detail = %(detail)s""",
              {**check, "scan": p["uid"]})
    if p["candidate"]:
        cols = ("expiry, root, dte, short_call_strike, long_call_strike, short_put_strike, long_put_strike, "
                "short_call_symbol, long_call_symbol, short_put_symbol, long_put_symbol, short_call_delta, "
                "long_call_delta, short_put_delta, long_put_delta, width, mid_credit, worst_credit, max_risk, "
                "max_risk_usd, pop, breakeven_put, breakeven_call, quantity, stop_amount_usd, iv_used, spx_spot, "
                "quote_source, quotes_json")
        names, vals = _cols(cols)
        _exec(cur, f"""INSERT INTO candidates (scan_id, mode, {names})
            SELECT id, mode, {vals} FROM scans WHERE uid = %(scan)s
            ON DUPLICATE KEY UPDATE candidates.id = candidates.id""", {**p["candidate"], "scan": p["uid"]})


def _w_trade_open(cur, p):
    cols = ("sqlite_trade_id, mode, mode_label, broker_validated, broker_open_order_id, entry_time, trade_date_et, "
            "expiry, root, dte_at_entry, quantity, short_call_strike, long_call_strike, short_put_strike, "
            "long_put_strike, width, entry_credit, entry_credit_usd, max_risk, max_risk_usd, pop, breakeven_put, "
            "breakeven_call, entry_spot, entry_vix, entry_pct_b, entry_iv, vix_regime, regime_label, "
            "entry_quote_source, profit_target_pct, profit_target_usd, stop_loss_enabled, stop_loss_pct, "
            "stop_loss_basis, stop_loss_confirm_checks, stop_amount_usd, time_exit_dte, account_number")
    names, vals = _cols(cols)
    _exec(cur, f"""INSERT INTO trades (uid, strategy_id, version_id, scan_id, app_run_id, {names})
        VALUES (%(uid)s, {STRATEGY}, {VERSION}, {SCAN}, {RUN}, {vals})
        ON DUPLICATE KEY UPDATE id = id""", p)
    if p.get("open_order"):
        _exec(cur, "UPDATE orders SET trade_id = (SELECT id FROM trades WHERE uid = %(uid)s) "
                    "WHERE uid = %(open_order)s", p)
        _exec(cur, "UPDATE trades SET account_number = COALESCE(account_number, "
                    "(SELECT account_number FROM orders WHERE uid = %(open_order)s)) WHERE uid = %(uid)s", p)
    for leg in p["legs"]:
        _exec(cur, """INSERT INTO trade_legs (trade_id, mode, leg_role, occ_symbol, option_type, strike, open_action,
                close_action, quantity, entry_delta, entry_bid, entry_ask, entry_fill_price)
            SELECT id, mode, %(role)s, %(symbol)s, %(option_type)s, %(strike)s, %(open_action)s, %(close_action)s,
                %(quantity)s, %(delta)s, %(bid)s, %(ask)s, %(fill)s
            FROM trades WHERE uid = %(trade)s
            ON DUPLICATE KEY UPDATE trade_legs.id = trade_legs.id""", {**leg, "trade": p["uid"]})


_EXTREMES = """max_favorable_pnl_usd = GREATEST(COALESCE(max_favorable_pnl_usd, %(mfe)s), COALESCE(%(mfe)s, max_favorable_pnl_usd)),
    max_adverse_pnl_usd = LEAST(COALESCE(max_adverse_pnl_usd, %(mae)s), COALESCE(%(mae)s, max_adverse_pnl_usd))"""


def _w_trade_close(cur, p):
    _exec(cur, f"""UPDATE trades SET status = %(status)s, exit_time = %(exit_time)s, exit_date_et = %(exit_date_et)s,
            exit_reason = %(exit_reason)s, exit_debit = %(exit_debit)s, exit_debit_usd = %(exit_debit_usd)s,
            exit_quote_source = %(exit_quote_source)s, settlement_spot = %(settlement_spot)s,
            realized_pnl_usd = %(realized_pnl_usd)s, pnl_pct_of_credit = %(pnl_pct_of_credit)s,
            pnl_pct_of_max_risk = %(pnl_pct_of_max_risk)s, days_held = %(days_held)s,
            broker_close_order_id = COALESCE(%(broker_close_order_id)s, broker_close_order_id),
            {_EXTREMES}
        WHERE uid = %(uid)s""", p)
    if p.get("close_order"):
        _exec(cur, "UPDATE orders SET trade_id = (SELECT id FROM trades WHERE uid = %(uid)s) "
                    "WHERE uid = %(close_order)s", p)
    for leg in p["legs"]:
        _exec(cur, f"""UPDATE trade_legs SET exit_bid = %(bid)s, exit_ask = %(ask)s, exit_fill_price = %(fill)s
            WHERE leg_role = %(role)s AND trade_id = {TRADE}""", {**leg, "trade": p["uid"]})


def _w_mark(cur, p):
    cols = ("mark_time, trade_date_et, mid_debit, worst_debit, pnl_mid_usd, pnl_worst_usd, cost_to_close_usd, "
            "days_left, stop_amount_usd, stop_breached, breach_count, action, quote_source, spx_spot, vix, quotes_json")
    names, vals = _cols(cols)
    _exec(cur, f"""INSERT INTO position_marks (uid, trade_id, mode, {names})
        SELECT %(uid)s, id, mode, {vals} FROM trades WHERE uid = %(trade)s
        ON DUPLICATE KEY UPDATE position_marks.id = position_marks.id""", p)
    _exec(cur, f"UPDATE trades SET {_EXTREMES} WHERE uid = %(trade)s", p)


def _w_order(cur, p):
    cols = ("source, purpose, mode, is_dry_run, account_number, broker_order_id, status, block_reason, reject_reason, "
            "errors_json, warnings_json, summary, order_type, time_in_force, price_effect, quantity, limit_price, "
            "submitted_at, trade_date_et, buying_power_change_usd, margin_requirement_usd, fees_usd, request_json, "
            "response_json")
    names, vals = _cols(cols)
    inserted = _exec(cur, f"""INSERT INTO orders (uid, strategy_id, version_id, scan_id, trade_id, app_run_id, {names})
        VALUES (%(uid)s, {STRATEGY}, {VERSION}, {SCAN}, {TRADE}, {RUN}, {vals})
        ON DUPLICATE KEY UPDATE id = id""", p)
    for leg in p["legs"]:
        _exec(cur, """INSERT INTO order_legs (order_id, mode, leg_seq, occ_symbol, action, quantity)
            SELECT id, mode, %(seq)s, %(symbol)s, %(action)s, %(quantity)s FROM orders WHERE uid = %(order)s
            ON DUPLICATE KEY UPDATE order_legs.id = order_legs.id""", {**leg, "order": p["uid"]})
    if inserted == 1:  # first time only, so a replay adds no duplicate history row
        _exec(cur, """INSERT INTO order_events (order_id, mode, event_time, status, detail)
            SELECT id, mode, %(submitted_at)s, %(status)s, %(reject_reason)s FROM orders WHERE uid = %(uid)s""", p)


def _w_order_status(cur, p):
    if p["event"]:
        _exec(cur, "UPDATE orders SET cancel_requested_at = COALESCE(cancel_requested_at, %(at)s) "
                    "WHERE uid = %(uid)s", p)
    else:
        _exec(cur, """UPDATE orders SET status = %(status)s, last_status_json = %(raw)s,
                reject_reason = COALESCE(%(detail)s, reject_reason),
                avg_fill_price = COALESCE(%(net_fill)s, avg_fill_price),
                filled_at = IF(%(status)s = 'Filled', COALESCE(filled_at, %(at)s), filled_at),
                cancelled_at = IF(%(status)s IN ('Cancelled', 'Expired'), COALESCE(cancelled_at, %(at)s), cancelled_at)
            WHERE uid = %(uid)s""", p)
        _exec(cur, """UPDATE orders SET seconds_to_fill = TIMESTAMPDIFF(MICROSECOND, submitted_at, filled_at) / 1000000,
                fill_vs_limit = IF(price_effect = 'Debit', limit_price - avg_fill_price, avg_fill_price - limit_price)
            WHERE uid = %(uid)s AND filled_at IS NOT NULL AND avg_fill_price IS NOT NULL""", p)
        for leg in p["legs"]:
            _exec(cur, """INSERT INTO order_legs (order_id, mode, leg_seq, occ_symbol, action, quantity,
                    remaining_quantity, filled_quantity, avg_fill_price)
                SELECT id, mode, %(seq)s, %(symbol)s, %(action)s, %(quantity)s, %(remaining)s, %(filled)s, %(avg)s
                FROM orders WHERE uid = %(order)s
                ON DUPLICATE KEY UPDATE order_legs.remaining_quantity = %(remaining)s,
                    order_legs.filled_quantity = %(filled)s, order_legs.avg_fill_price = %(avg)s""",
                  {**leg, "order": p["uid"]})
            for fill in leg["fills"]:
                _exec(cur, """INSERT INTO fills (order_id, order_leg_id, mode, fill_seq, occ_symbol, action, quantity,
                        fill_price, seen_at)
                    SELECT o.id, l.id, o.mode, %(fill_seq)s, %(symbol)s, %(action)s, %(quantity)s, %(price)s, %(at)s
                    FROM orders o JOIN order_legs l ON l.order_id = o.id AND l.occ_symbol = %(symbol)s
                    WHERE o.uid = %(order)s
                    ON DUPLICATE KEY UPDATE fills.id = fills.id""",
                            {**fill, "seq": leg["seq"], "symbol": leg["symbol"], "action": leg["action"],
                             "order": p["uid"], "at": p["at"]})
    _exec(cur, """INSERT INTO order_events (order_id, mode, event_time, status, detail, raw_json)
        SELECT id, mode, %(at)s, %(status)s, %(detail)s, %(raw)s FROM orders WHERE uid = %(uid)s""", p)


def _w_event(cur, p):
    _exec(cur, f"""INSERT INTO events (uid, sqlite_event_id, strategy_id, trade_id, scan_id, app_run_id, mode, event_time,
            trade_date_et, level, message)
        VALUES (%(uid)s, %(sqlite_event_id)s, {STRATEGY}, {TRADE}, {SCAN}, {RUN},
            COALESCE((SELECT mode FROM trades WHERE uid = %(trade)s), (SELECT mode FROM scans WHERE uid = %(scan)s),
                     %(mode)s),
            %(event_time)s, %(trade_date_et)s, %(level)s, %(message)s)
        ON DUPLICATE KEY UPDATE id = id""", p)


def _w_control(cur, p):
    cols, vals = _cols("uid, changed_at, trade_date_et, command, source, source_detail, applied, error, "
                       "trading_enabled, safe_mode, cooldown_until, state_json")
    _exec(cur, f"INSERT INTO control_changes (app_run_id, {cols}) VALUES ({RUN}, {vals}) "
                f"ON DUPLICATE KEY UPDATE id = id", p)


def _w_breaker(cur, p):
    cols, vals = _cols("uid, event, event_time, trade_date_et, mode, day_pnl_usd, limit_usd, source")
    _exec(cur, f"INSERT INTO daily_breaker (strategy_id, app_run_id, {cols}) VALUES ({STRATEGY}, {RUN}, {vals}) "
                f"ON DUPLICATE KEY UPDATE id = id", p)


def _w_api_request(cur, p):
    _exec(cur, """INSERT INTO api_request_counts
            (request_key, provider, request_name, total_requests, today_requests, today_date, last_request)
        VALUES (SHA2(CONCAT(%(provider)s, CHAR(0), %(request_name)s), 256),
            %(provider)s, %(request_name)s, 1, 1, UTC_DATE(), UTC_TIMESTAMP(6))
        ON DUPLICATE KEY UPDATE total_requests = total_requests + 1,
            today_requests = IF(today_date = UTC_DATE(), today_requests + 1, 1),
            today_date = UTC_DATE(), last_request = UTC_TIMESTAMP(6)""", p)


# ---------------- trading framework (app/services/framework, sql/005_framework.sql) ----------------
def _fw_time(ts):
    return None if ts is None else utc_text(datetime.fromtimestamp(float(ts), timezone.utc))


def _w_fw_config(cur, p):
    _exec(cur, """INSERT INTO fw_configurations (config_hash, name, kind, body)
        VALUES (%(hash)s, %(name)s, %(kind)s, %(body)s) ON DUPLICATE KEY UPDATE id = id""", p)


def _w_fw_order(cur, p):
    _exec(cur, """INSERT INTO fw_orders (uid, client_id, strategy, mode, symbol, side, quantity, order_type, intent,
            limit_price, stop_price, status, filled_quantity, avg_fill_price, broker_order_id, reason, reject_reason,
            submitted_at, updated_at)
        VALUES (%(id)s, %(client_id)s, %(strategy)s, %(mode)s, %(symbol)s, %(side)s, %(qty)s, %(type)s, %(intent)s,
            %(limit_price)s, %(stop_price)s, %(status)s, %(filled_qty)s, %(avg_fill_price)s, %(broker_order_id)s,
            %(reason)s, %(reject_reason)s, %(submitted_at)s, %(updated_at)s)
        ON DUPLICATE KEY UPDATE status = VALUES(status), filled_quantity = VALUES(filled_quantity),
            avg_fill_price = VALUES(avg_fill_price), broker_order_id = VALUES(broker_order_id),
            reject_reason = VALUES(reject_reason), updated_at = VALUES(updated_at)""", p)


def _w_fw_execution(cur, p):
    _exec(cur, """INSERT INTO fw_executions (uid, order_uid, strategy, mode, symbol, side, quantity, price,
            commission_usd, slippage, intent, executed_at)
        VALUES (%(id)s, %(order_id)s, %(strategy)s, %(mode)s, %(symbol)s, %(side)s, %(qty)s, %(price)s,
            %(commission)s, %(slippage)s, %(intent)s, %(executed_at)s)
        ON DUPLICATE KEY UPDATE id = id""", p)


def _w_fw_trade(cur, p):
    _exec(cur, """INSERT INTO fw_trades (uid, strategy, mode, symbol, side, quantity, entry_at, entry_price, exit_at,
            exit_price, exit_date_et, pnl_usd, commission_usd, r_multiple, bars_held, mae_usd, mfe_usd, entry_reason,
            exit_reason)
        VALUES (%(id)s, %(strategy)s, %(mode)s, %(symbol)s, %(side)s, %(qty)s, %(entry_at)s, %(entry_price)s,
            %(exit_at)s, %(exit_price)s, %(exit_date_et)s, %(pnl)s, %(commission)s, %(r_multiple)s, %(bars_held)s,
            %(mae)s, %(mfe)s, %(entry_reason)s, %(exit_reason)s)
        ON DUPLICATE KEY UPDATE id = id""", p)


def _w_fw_metrics(cur, p):
    _exec(cur, """INSERT INTO fw_metrics (kind, name, config_hash, mode, body)
        VALUES (%(kind)s, %(name)s, %(config_hash)s, %(mode)s, %(body)s)""", p)


WRITERS = {
    "run_start": _w_run_start, "run_end": _w_run_end, "version": _w_version, "settings": _w_settings,
    "scan": _w_scan, "trade_open": _w_trade_open, "trade_close": _w_trade_close, "mark": _w_mark,
    "order": _w_order, "order_status": _w_order_status, "event": _w_event, "control": _w_control,
    "breaker": _w_breaker, "api_request": _w_api_request,
    "fw_config": _w_fw_config, "fw_order": _w_fw_order, "fw_execution": _w_fw_execution, "fw_trade": _w_fw_trade,
    "fw_metrics": _w_fw_metrics,
}


def apply_op(conn, op: dict) -> None:
    """Run one recorded write in its own transaction."""
    params = {"strategy": STRATEGY_CODE, "run": op.get("run"), "version": None, "scan": None, "trade": None,
              **op["data"]}
    try:
        with conn.cursor() as cur:
            WRITERS[op["op"]](cur, params)
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


class _Writer:
    """The single background thread that talks to MySQL, with the on-disk retry queue."""

    _STOP = object()

    def __init__(self, pool, pending_file, failed_file, notify, sql_dir, retry_seconds, alert_seconds):
        self.pool, self.pending_file, self.failed_file = pool, Path(pending_file), Path(failed_file)
        self.notify, self.sql_dir = notify, sql_dir
        self.retry_seconds, self.alert_seconds = retry_seconds, alert_seconds
        self.q: queue.Queue = queue.Queue(maxsize=QUEUE_MAX)
        self.file_lock = threading.Lock()
        self.in_file = _count_lines(self.pending_file)
        self.failed = _count_lines(self.failed_file)
        self.connected: bool | None = None  # None until the first attempt
        self.last_error: str | None = None
        self.migrated = False
        self.next_retry = 0.0
        self.last_alert: float | None = None
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._run, name="mysql-writer", daemon=True)

    # ----- called from any thread -----
    def submit(self, op: dict) -> None:
        try:
            self.q.put_nowait(op)
        except queue.Full:  # never wait on the database
            self._append(op)

    def stop(self, timeout: float) -> None:
        try:
            self.q.put(self._STOP, timeout=1)
        except queue.Full:
            pass
        self.thread.join(timeout)
        while True:  # anything the thread didn't get to is kept for the next start
            try:
                op = self.q.get_nowait()
            except queue.Empty:
                break
            if op is not self._STOP:
                self._append(op)
        self.pool.close_all()

    # ----- writer thread -----
    def _run(self) -> None:
        try:
            self._apply(None)  # connect and migrate now, so the startup status is accurate
            self._ok()
        except Exception as exc:
            self._down(exc)
        self.ready.set()
        while True:
            try:
                op = self.q.get(timeout=0.5)
            except queue.Empty:
                op = None
            try:
                if op is self._STOP:
                    return
                if op is not None:
                    self._handle(op)
                if self.in_file and time.monotonic() >= self.next_retry:
                    self._drain()
            except Exception as exc:  # the writer must never die
                _log(f"writer error: {type(exc).__name__}: {exc}")
            finally:
                if op is not None:
                    self.q.task_done()

    def _apply(self, op) -> None:
        with self.pool.connection() as conn:
            if not self.migrated:
                try:
                    run_migrations(conn, self.sql_dir)
                except Exception as exc:
                    raise MigrationError(f"migrations failed: {type(exc).__name__}: {exc}") from exc
                self.migrated = True
            if op is not None:
                apply_op(conn, op)

    def _handle(self, op: dict) -> None:
        if self.in_file or time.monotonic() < self.next_retry:
            self._append(op)  # keep order behind queued writes; don't hammer a server that is down
            return
        try:
            self._apply(op)
            self._ok()
        except Exception as exc:
            if is_transient(exc):
                self._append(op)
                self._down(exc)
            else:
                self._dead_letter(op, exc)

    def _drain(self) -> None:
        with self.file_lock:
            lines = _read_lines(self.pending_file)
        done, saved = 0, 0
        try:
            for i, line in enumerate(lines):
                try:
                    op = json.loads(line)
                    self._apply(op)
                    saved += 1
                except Exception as exc:
                    if is_transient(exc):
                        self._down(exc)
                        break
                    self._dead_letter(line, exc)
                done = i + 1
        finally:
            with self.file_lock:
                remaining = _read_lines(self.pending_file)[done:]  # other threads only ever append
                _write_lines(self.pending_file, remaining)
                self.in_file = len(remaining)
        if not self.in_file:
            if saved:
                _log(f"saved {saved} queued write(s) from {self.pending_file.name}")
            self._ok(saved)

    def _append(self, op) -> None:
        with self.file_lock:
            with self.pending_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(op, default=str) + "\n")
            self.in_file += 1

    def _dead_letter(self, op, exc) -> None:
        record = {"failed_at": utc_text(), "error": f"{type(exc).__name__}: {exc}",
                  "op": op if isinstance(op, dict) else str(op)}
        with self.file_lock:
            with self.failed_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, default=str) + "\n")
            self.failed += 1
        _log(f"write rejected by MySQL, moved to {self.failed_file.name}: {record['error']}")
        self._alert(f"❗ A trade-database write was rejected by MySQL and saved to {self.failed_file.name}: "
                    f"{record['error'][:300]}")

    def _ok(self, saved: int = 0) -> None:
        if self.connected is False:
            _log("MySQL is reachable again")
            self._alert("✅ MySQL trade database is back"
                        + (f" - {saved} queued write(s) saved." if saved else "."))
        self.connected, self.last_error = True, None

    def _down(self, exc) -> None:
        err = f"{type(exc).__name__}: {exc}"[:300]
        first = self.connected is not False
        self.connected, self.last_error = False, err
        self.next_retry = time.monotonic() + self.retry_seconds
        if first:
            _log(f"MySQL unavailable ({err}); writes are queued in {self.pending_file.name}")
        self._alert(f"❗ MySQL trade database unavailable ({err}). {self.in_file} write(s) are saved in "
                    f"{self.pending_file.name} and retried every {self.retry_seconds:g}s - trading continues.")

    def _alert(self, msg: str) -> None:
        now = time.monotonic()
        if self.last_alert is not None and now - self.last_alert < self.alert_seconds:
            return
        self.last_alert = now
        try:
            self.notify(msg)
        except Exception:
            pass


def _read_lines(path: Path) -> list[str]:
    try:
        return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except FileNotFoundError:
        return []


def _write_lines(path: Path, lines: list[str]) -> None:
    if not lines:
        path.unlink(missing_ok=True)
        return
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _count_lines(path: Path) -> int:
    return len(_read_lines(path))


# ---------------- lifecycle ----------------
def init(connect_fn=None, pending_file: Path = PENDING_FILE, failed_file: Path = FAILED_FILE, notify=None,
         sql_dir: Path = SQL_DIR, retry_seconds: float = RETRY_SECONDS, alert_seconds: float = ALERT_SECONDS,
         wait: float = 0.0) -> dict:
    """Start recording. `wait` seconds at most for the first connection attempt (for an accurate status line).
    Without MYSQL_USER or PyMySQL recording stays off and every record_*() is a no-op."""
    global _writer, _target, _disabled_reason
    if _writer is not None:
        return status()
    if connect_fn is None:
        try:
            import pymysql  # noqa: F401
        except ImportError:
            _disabled_reason = "PyMySQL is not installed (pip install -r requirements.txt)"
            return status()
        settings = connection_settings()
        if not settings["user"]:
            _disabled_reason = "not configured (set MYSQL_USER and MYSQL_PASSWORD in .env)"
            return status()
        _target = describe_target(settings)
        connect_fn = functools.partial(connect, settings)
    if notify is None:
        from app.services.notify_slack import send_slack as notify
    file_hash(STRATEGY_SCRIPT)
    git_info()  # both cached now so no trading thread ever waits for them
    _writer = _Writer(ConnectionPool(connect_fn), pending_file, failed_file, notify, sql_dir, retry_seconds,
                      alert_seconds)
    _writer.thread.start()
    if wait:
        _writer.ready.wait(wait)
    return status()


def shutdown(timeout: float = 5.0) -> None:
    """Stop the writer, keeping anything unsaved in the pending file for the next start."""
    global _writer, _run_uid
    w, _writer = _writer, None
    if w is not None:
        w.stop(timeout)
    _run_uid = None
    with _lock:
        _versions_sent.clear()
        _marks.clear()
        _order_seen.clear()


def flush(timeout: float = 10.0) -> bool:
    """Wait until every queued write has been handled (saved, or moved to the pending file)."""
    w = _writer
    if w is None:
        return True
    deadline = time.monotonic() + timeout
    while w.q.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(0.01)
    return not w.q.unfinished_tasks


def status() -> dict:
    w = _writer
    if w is None:
        return {"enabled": False, "state": "off", "connected": False, "pending": 0, "failed": 0,
                "error": _disabled_reason, "target": _target}
    state = "connecting" if w.connected is None else "connected" if w.connected else "unavailable"
    return {"enabled": True, "state": state, "connected": bool(w.connected), "pending": w.in_file + w.q.qsize(),
            "failed": w.failed, "error": w.last_error, "target": _target}


def status_line() -> str:
    s = status()
    if not s["enabled"]:
        return f"Database: off - {s['error']}"
    pending = f"{s['pending']} write{'s' if s['pending'] != 1 else ''} pending"
    where = f" ({s['target']})" if s["target"] else ""
    if s["state"] == "connected":
        line = f"Database: connected{where} / {pending}"
    elif s["state"] == "connecting":
        line = f"Database: connecting{where} / {pending}"
    else:
        line = f"Database: UNAVAILABLE{where} - {s['error']} / {pending} (trading continues)"
    if s["failed"]:
        line += f" / {s['failed']} rejected in {FAILED_FILE.name}"
    return line


def api_request_counts() -> list[dict]:
    """Read request totals by provider and operation from MySQL."""
    w = _writer
    if w is None:
        raise RuntimeError(status()["error"])
    with w.pool.connection() as conn:
        try:
            with conn.cursor() as cur:
                cur.execute("""SELECT provider, request_name, total_requests,
                        IF(today_date = UTC_DATE(), today_requests, 0) AS today_requests, last_request
                    FROM api_request_counts
                    ORDER BY provider, total_requests DESC, request_name""")
                columns = [column[0] for column in cur.description]
                rows = [dict(zip(columns, row)) for row in cur.fetchall()]
            return rows
        finally:
            conn.rollback()


def _enabled(fn):
    """Decorator: a no-op while recording is off, and never raises - a recording problem can't break trading."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if _writer is None:
            return None
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            _log(f"could not record ({fn.__name__}): {type(exc).__name__}: {exc}")
            return None
    return wrapper


def _submit(op: str, data: dict) -> None:
    w = _writer
    if w is None:
        return
    # A JSON round trip snapshots the data (callers keep mutating their dicts) and proves it can be queued.
    w.submit(json.loads(json.dumps({"op": op, "run": _run_uid, "queued_at": utc_text(), "data": data},
                                   default=str)))


# ---------------- ids shared with spx_condor.db ----------------
def sqlite_source_uid(db_path) -> str:
    """A uid stored in the SQLite file's state table, naming that file as a source of trades and events."""
    key = str(Path(db_path).resolve())
    with _lock:
        if key in _sources:
            return _sources[key]
    with closing(sqlite3.connect(db_path, timeout=10)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT OR IGNORE INTO state (key, value) VALUES ('mysql_source_uid', ?)",
                     (json.dumps(new_uid()),))
        conn.commit()
        value = json.loads(conn.execute("SELECT value FROM state WHERE key = 'mysql_source_uid'").fetchone()[0])
    with _lock:
        _sources[key] = value
    return value


def trade_uid_for(db_path, trade_id) -> str:
    return stable_uid(sqlite_source_uid(db_path), "trade", int(trade_id))


@_enabled
def trade_uid(db_path, trade_id) -> str:
    """uid of an spx_condor.db trade in MySQL (None while recording is off)."""
    return trade_uid_for(db_path, trade_id)


def order_uid(broker_order_id=None, scan_uid=None, purpose=None) -> str:
    """Tastytrade orders are keyed by their order number, a strategy dry-run by its scan, anything else randomly."""
    if broker_order_id not in (None, ""):
        return stable_uid("tasty-order", broker_order_id)
    if scan_uid:
        return stable_uid("scan-order", scan_uid, purpose)
    return new_uid()


# ---------------- versions ----------------
def version_settings(settings: dict) -> dict:
    """The settings that define a strategy version (numbers normalised so 15 and 15.0 hash the same)."""
    out = {}
    for key in sorted(settings):
        if key in UNVERSIONED_SETTINGS:
            continue
        value = settings[key]
        out[key] = float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else value
    return out


def settings_hash(settings: dict) -> str:
    text = json.dumps(version_settings(settings), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def version_uid(settings: dict, code_hash: str | None = None) -> str:
    code_hash = code_hash or file_hash(STRATEGY_SCRIPT) or "unknown"
    return stable_uid("version", STRATEGY_CODE, settings_hash(settings), code_hash)


@_enabled
def ensure_version(settings: dict) -> str:
    """uid of the version for these settings and the running spx_condor.py; its row is written the first time."""
    code = file_hash(STRATEGY_SCRIPT) or "unknown"
    uid = version_uid(settings, code)
    with _lock:
        if uid in _versions_sent:
            return uid
        _versions_sent.add(uid)
    commit, dirty = git_info()
    _submit("version", {"uid": uid, "at": utc_text(), "settings_json": json.dumps(version_settings(settings)),
                        "settings_hash": settings_hash(settings), "code_file": STRATEGY_SCRIPT.name,
                        "code_hash": code, "git_commit": commit, "git_dirty": dirty, "label": None})
    return uid


# ---------------- record_* (called from the trading code; each returns immediately) ----------------
@_enabled
def record_api_request(provider: str, request_name: str) -> None:
    """Queue one counter increment without waiting for MySQL."""
    _submit("api_request", {"provider": str(provider)[:80], "request_name": str(request_name)[:200]})


@_enabled
def start_run(trader=None, settings=None, app: str = "options_dashboard") -> None:
    """An app_runs row for this process: scripts and their hashes, git commit, Python, host, order mode."""
    global _run_uid
    _run_uid = new_uid()
    commit, dirty = git_info()
    s = settings or {}
    account = getattr(trader, "account", None)
    if not account and hasattr(trader, "cfg"):
        account = trader.cfg("TASTY_ACCOUNT") or None
    _submit("run_start", {
        "uid": _run_uid, "started_at": utc_text(), "app": app, "host": socket.gethostname(), "pid": os.getpid(),
        "python_version": platform.python_version(), "git_commit": commit, "git_dirty": dirty,
        "scripts_json": json.dumps({Path(n).name: file_hash(HERE / n) for n in RUN_SCRIPTS if (HERE / n).is_file()}),
        "mode": current_mode(),
        "dry_run": getattr(trader, "dry_run", None), "tasty_env": getattr(trader, "env", None),
        "tasty_configured": getattr(trader, "configured", None), "spx_live": s.get("SPX_LIVE"),
        "spx_engine_enabled": s.get("SPX_ENGINE_ENABLED"), "account_number": account,
    })
    if settings:
        ensure_version(settings)


@_enabled
def end_run(reason: str = "stopped") -> None:
    if _run_uid:
        _submit("run_end", {"uid": _run_uid, "at": utc_text(), "reason": reason})


@_enabled
def record_settings_change(before: dict, after: dict, change_type: str = "change", source: str = "strategy_page",
                           at=None) -> None:
    """settings_changes rows for every key that changed (a reset that changed nothing is still recorded)."""
    changed = [k for k in after if before.get(k) != after.get(k)]
    if not changed and change_type == "change":
        return
    op = new_uid()
    rows = [{"uid": stable_uid(op, k), "key": k, "old": json.dumps(before.get(k)), "new": json.dumps(after.get(k))}
            for k in changed] or [{"uid": stable_uid(op, "(all)"), "key": "(all)", "old": None, "new": None}]
    _submit("settings", {"changed_at": utc_text(at), "trade_date_et": et_date(at), "change_type": change_type,
                         "source": source, "mode": current_mode(), "version": ensure_version(after), "rows": rows})


def _outcome(res: dict) -> str:
    if res.get("error"):
        return "error"
    if res.get("opened"):
        return "opened"
    if not res["checks"] and res.get("decision", "").startswith("A condor is already open"):
        return "position_open"
    if res["checks"] and all(c["ok"] for c in res["checks"]):
        return "order_failed" if res["execute"] else "would_trade"
    return "no_trade"


@_enabled
def record_scan(res: dict, settings: dict, md: dict, at=None) -> None:
    """A scans row (plus scan_checks and the candidate) for one entry-checklist run, preview or real.
    Safe to call again for the same scan: the outcome and decision are updated."""
    checks = res.get("checks") or []
    failed = [c for c in checks if not c["ok"]]
    market = res.get("market") or {}
    cand = res.get("candidate") or {}
    mode = mode_of(md)
    vix = cand.get("vix", market.get("vix"))
    label = cand.get("regime") or market.get("regime")
    candidate = None
    if cand.get("symbols"):
        quotes = cand.get("quotes") or {}
        qty = cand.get("quantity")
        candidate = {
            "expiry": cand["expiry"], "root": cand["root"], "dte": cand["dte"], "width": num(cand["width"], 2),
            **{f"{LEG_ROLES[k]}_strike": num(cand[LEG_STRIKES[k]], 2) for k in LEGS},
            **{f"{LEG_ROLES[k]}_symbol": _occ(cand["symbols"][k]) for k in LEGS},
            **{f"{LEG_ROLES[k]}_delta": num((cand.get("deltas") or {}).get(k), 5) for k in LEGS},
            "mid_credit": num(cand.get("mid_credit")), "worst_credit": num(cand.get("worst_credit")),
            "max_risk": num(cand.get("max_risk")),
            "max_risk_usd": num(cand["max_risk"] * MULT * qty) if cand.get("max_risk") is not None and qty else None,
            "pop": num(cand.get("pop"), 6), "breakeven_put": num(cand.get("breakeven_put")),
            "breakeven_call": num(cand.get("breakeven_call")), "quantity": qty,
            "stop_amount_usd": num(cand.get("stop_amount")), "iv_used": num(cand.get("sigma"), 6),
            "spx_spot": num(cand.get("spot")), "quote_source": cand.get("quote_source"),
            "quotes_json": json.dumps(quotes) if quotes else None,
        }
    _submit("scan", {
        "uid": res["uid"], "version": ensure_version(settings), "scanned_at": utc_text(at), "trade_date_et": et_date(at),
        "scan_type": "execute" if res.get("execute") else "preview", "mode": mode, "mode_label": md.get("label"),
        "outcome": _outcome(res), "decision": (res.get("decision") or "")[:1000],
        "first_failed_check": failed[0]["name"] if failed else None,
        "checks_passed": len(checks) - len(failed), "checks_failed": len(failed),
        "spx_spot": num(cand.get("spot", market.get("spot"))), "vix": num(vix),
        "vix_regime": regime_code(label, vix, settings), "regime_label": label,
        "pct_b": num(cand.get("pct_b", market.get("pct_b")), 6), "iv_used": num(cand.get("sigma"), 6),
        "expiry": cand.get("expiry"), "dte": cand.get("dte"),
        "checks": [{"seq": i, "name": c["name"][:60], "passed": bool(c["ok"]), "detail": str(c["detail"])[:1000]}
                   for i, c in enumerate(checks, 1)],
        "candidate": candidate,
    })


def _leg_fills(order) -> dict:
    """{OCC symbol: average fill price} from a Tastytrade order summary."""
    out = {}
    for leg in (order or {}).get("legs") or []:
        fills = leg.get("fills") or []
        qty = sum(f.get("quantity") or 0 for f in fills)
        if qty:
            out[_occ(leg.get("symbol"))] = sum((f.get("price") or 0) * (f.get("quantity") or 0) for f in fills) / qty
    return out


def _net_fill_price(order: dict):
    """Net per-share fill in the order's own sign (credit for Credit orders, debit for Debit), or None."""
    legs = order.get("legs") or []
    total = 0.0
    for leg in legs:
        fills = leg.get("fills") or []
        qty = sum(f.get("quantity") or 0 for f in fills)
        if not qty:
            return None
        avg = sum((f.get("price") or 0) * (f.get("quantity") or 0) for f in fills) / qty
        total += avg if str(leg.get("action", "")).startswith("Sell") else -avg
    if not legs:
        return None
    return round(total if order.get("price_effect") != "Debit" else -total, 4)


def _fills_seen(order: dict) -> int:
    return sum(len(leg.get("fills") or []) for leg in (order or {}).get("legs") or [])


@_enabled
def record_trade_open(db_path, trade_id, cand: dict, qty: int, credit: float, max_risk: float, stop, s: dict,
                      md: dict, at=None, broker_order_id=None, filled=None) -> None:
    """A trades row plus its 4 trade_legs, and the link from the opening order to the trade."""
    uid = trade_uid_for(db_path, trade_id)
    fills = _leg_fills(filled)
    quotes = cand.get("quotes") or {}
    legs = []
    for k in LEGS:
        q = quotes.get(k) or {}
        occ = _occ(cand["symbols"][k])
        paper_fill = q.get("bid") if OPEN_ACTIONS[k].startswith("Sell") else q.get("ask")
        legs.append({"role": LEG_ROLES[k], "symbol": occ, "option_type": "C" if k[0] == "c" else "P",
                     "strike": num(cand[LEG_STRIKES[k]], 2), "open_action": OPEN_ACTIONS[k],
                     "close_action": CLOSE_ACTIONS[k], "quantity": qty,
                     "delta": num((cand.get("deltas") or {}).get(k), 5), "bid": num(q.get("bid")),
                     "ask": num(q.get("ask")), "fill": num(fills.get(occ) if fills else paper_fill)})
    validated = bool(md.get("validate"))
    open_order = order_uid(broker_order_id, cand.get("scan_uid"), "open") if broker_order_id or validated else None
    _submit("trade_open", {
        "uid": uid, "sqlite_trade_id": int(trade_id), "version": ensure_version(s), "scan": cand.get("scan_uid"),
        "mode": mode_of(md), "mode_label": md.get("label"), "broker_validated": validated,
        "broker_open_order_id": str(broker_order_id) if broker_order_id else None, "open_order": open_order,
        "entry_time": utc_text(at), "trade_date_et": et_date(at), "expiry": cand["expiry"], "root": cand["root"],
        "dte_at_entry": cand.get("dte"), "quantity": qty,
        **{f"{LEG_ROLES[k]}_strike": num(cand[LEG_STRIKES[k]], 2) for k in LEGS},
        "width": num(cand.get("width"), 2), "entry_credit": num(credit), "entry_credit_usd": num(credit * MULT * qty),
        "max_risk": num(max_risk), "max_risk_usd": num(max_risk * MULT * qty), "pop": num(cand.get("pop"), 6),
        "breakeven_put": num(cand.get("breakeven_put")), "breakeven_call": num(cand.get("breakeven_call")),
        "entry_spot": num(cand.get("spot")), "entry_vix": num(cand.get("vix")), "entry_pct_b": num(cand.get("pct_b"), 6),
        "entry_iv": num(cand.get("sigma"), 6), "vix_regime": regime_code(cand.get("regime"), cand.get("vix"), s),
        "regime_label": cand.get("regime"), "entry_quote_source": cand.get("quote_source"),
        "profit_target_pct": num(s["SPX_PROFIT_TARGET_PCT"]),
        "profit_target_usd": num(credit * s["SPX_PROFIT_TARGET_PCT"] * MULT * qty),
        "stop_loss_enabled": bool(s["SPX_STOP_LOSS_ENABLED"]), "stop_loss_pct": num(s["SPX_STOP_LOSS_PCT"]),
        "stop_loss_basis": s["SPX_STOP_LOSS_BASIS"], "stop_loss_confirm_checks": s["SPX_STOP_LOSS_CONFIRM_CHECKS"],
        "stop_amount_usd": num(stop), "time_exit_dte": s["SPX_TIME_EXIT_DTE"], "account_number": None,
        "legs": legs,
    })


def close_data(uid: str, pos: dict, debit: float, reason: str, realized: float, at, broker_order_id=None,
               quotes=None, source=None, filled=None, spot=None, mfe=None, mae=None) -> dict:
    """The trade_close write for an spx_condor.db trade row (also used by the SQLite import)."""
    qty, credit, max_risk = pos["quantity"], pos["entry_credit"], pos["max_risk"]
    fills = _leg_fills(filled)
    strikes = {"cs": pos["kc_s"], "cl": pos["kc_l"], "ps": pos["kp_s"], "pl": pos["kp_l"]}
    legs = []
    for k in LEGS:
        q = (quotes or {}).get(k) or {}
        occ = _occ(pos["symbols"][k])
        if reason == "expired" and spot is not None:
            fill = max(spot - strikes[k], 0) if k[0] == "c" else max(strikes[k] - spot, 0)  # intrinsic value
        elif fills:
            fill = fills.get(occ)
        else:
            fill = q.get("bid") if CLOSE_ACTIONS[k].startswith("Sell") else q.get("ask")
        legs.append({"role": LEG_ROLES[k], "bid": num(q.get("bid")), "ask": num(q.get("ask")), "fill": num(fill)})
    held = (_dt(at) - _dt(pos["opened_at"])).total_seconds() / 86400 if pos.get("opened_at") else None
    credit_usd, risk_usd = credit * MULT * qty, (max_risk or 0) * MULT * qty
    return {
        "uid": uid, "status": "stopped" if reason == "stop_loss" else "closed",
        "exit_time": utc_text(at), "exit_date_et": et_date(at), "exit_reason": reason, "exit_debit": num(debit),
        "exit_debit_usd": num(debit * MULT * qty), "exit_quote_source": source,
        "settlement_spot": num(spot) if reason == "expired" else None, "realized_pnl_usd": num(realized),
        "pnl_pct_of_credit": num(realized / credit_usd * 100) if credit_usd > 0 else None,
        "pnl_pct_of_max_risk": num(realized / risk_usd * 100) if risk_usd > 0 else None,
        "days_held": num(held), "broker_close_order_id": str(broker_order_id) if broker_order_id else None,
        "close_order": order_uid(broker_order_id) if broker_order_id else None,
        "mfe": num(mfe), "mae": num(mae), "legs": legs,
    }


@_enabled
def record_trade_close(db_path, pos: dict, debit: float, reason: str, realized: float, at=None, broker_order_id=None,
                       quotes=None, source=None, filled=None, spot=None) -> None:
    """Exit of a trade (profit_target / stop_loss / time_exit / manual / expired) with its P&L and exit prices."""
    uid = trade_uid_for(db_path, pos["id"])
    with _lock:
        seen = _marks.pop(uid, {})
    _submit("trade_close", close_data(uid, pos, debit, reason, realized, at, broker_order_id, quotes, source, filled,
                                      spot, seen.get("mfe"), seen.get("mae")))


@_enabled
def record_mark(db_path, pos: dict, ev: dict, quotes: dict, at=None, market=None) -> None:
    """A position_marks row for a monitoring check - at most one per MARK_SECONDS unless something changed
    (stop breach, breach count, exit decision or quote source). The best/worst P&L is tracked on every check."""
    uid = trade_uid_for(db_path, pos["id"])
    now = _dt(at)
    pnl = ev.get("pnl_mid")
    key = (ev.get("stop_breached"), ev.get("breaches"), ev.get("action"), ev.get("source"))
    with _lock:
        st = _marks.setdefault(uid, {"last": None, "key": None, "mfe": None, "mae": None})
        if pnl is not None:
            st["mfe"] = pnl if st["mfe"] is None else max(st["mfe"], pnl)
            st["mae"] = pnl if st["mae"] is None else min(st["mae"], pnl)
        if st["last"] is not None and key == st["key"] and (now - st["last"]).total_seconds() < MARK_SECONDS:
            return
        st.update(last=now, key=key)
        mfe, mae = st["mfe"], st["mae"]
    ctx = {}
    if market is not None and hasattr(market, "context"):
        try:
            ctx = market.context() or {}
        except Exception:
            ctx = {}
    qty = pos["quantity"]
    _submit("mark", {
        "uid": new_uid(), "trade": uid, "mark_time": utc_text(now), "trade_date_et": et_date(now),
        "mid_debit": num(ev.get("mid_debit")), "worst_debit": num(ev.get("worst_debit")), "pnl_mid_usd": num(pnl),
        "pnl_worst_usd": num(ev.get("pnl_worst")),
        "cost_to_close_usd": num(ev["worst_debit"] * MULT * qty) if ev.get("worst_debit") is not None else None,
        "days_left": ev.get("days_left"), "stop_amount_usd": num(ev.get("stop_amount")),
        "stop_breached": bool(ev.get("stop_breached")), "breach_count": ev.get("breaches") or 0,
        "action": ev.get("action"), "quote_source": ev.get("source"), "spx_spot": num(ctx.get("spot")),
        "vix": num(ctx.get("vix")), "quotes_json": json.dumps(quotes) if quotes else None, "mfe": num(mfe),
        "mae": num(mae),
    })


def _summary(ticket: dict) -> str:
    qty = ticket.get("quantity")
    legs = " / ".join(f"{l.get('action')} {qty}x {str(l.get('symbol') or '').replace(' ', '')}"
                      for l in ticket.get("legs") or [])
    price = num(ticket.get("price"), 2)
    return f"{legs or 'order'}{f' @ {price:.2f}' if price is not None else ''} {ticket.get('price_effect') or ''}".strip()


@_enabled
def record_order(ticket: dict, result: dict | None = None, *, source: str, purpose: str, mode=None,
                 scan_uid=None, trade_uid=None, settings=None, blocked: str | None = None, error=None, at=None):
    """An orders row for anything sent to (or stopped before) Tastytrade: strategy and manual orders,
    dry-run validations, previews, trade-control blocks, rejections and errors. Returns the order uid."""
    result = result or {}
    order = result.get("order") or {}
    broker_id = order.get("id")
    is_dry = purpose == "preview" or bool(result.get("dry_run"))
    errors = list(result.get("errors") or getattr(error, "messages", None) or [])
    if blocked:
        status = "blocked"
    elif error is not None:
        status = "invalid" if isinstance(error, ValueError) else "rejected" if hasattr(error, "messages") else "error"
    elif is_dry:
        status = "dry_run_rejected" if errors or result.get("ok") is False else "dry_run_ok"
    else:
        status = order.get("status") or ("rejected" if errors else "Received")
    sent = error is None and not blocked
    uid = order_uid(broker_id, scan_uid if source == "strategy" else None, purpose)
    ticket = ticket or {}
    _submit("order", {
        "uid": uid, "source": source, "purpose": purpose, "strategy": STRATEGY_CODE if source == "strategy" else None,
        "version": version_uid(settings) if settings else None, "scan": scan_uid, "trade": trade_uid,
        "mode": "paper" if is_dry or (not sent and mode_of(mode) == "paper") else "live", "is_dry_run": is_dry,
        "account_number": result.get("account"), "broker_order_id": str(broker_id) if broker_id else None,
        "status": status, "block_reason": (blocked or None) and str(blocked)[:500],
        "reject_reason": ("; ".join(map(str, errors)) or (str(error) if error is not None else None)
                          or order.get("reject_reason")),
        "errors_json": json.dumps(errors) if errors else None,
        "warnings_json": json.dumps(result.get("warnings")) if result.get("warnings") else None,
        "summary": _summary(ticket)[:500], "order_type": order.get("order_type") or "Limit",
        "time_in_force": ticket.get("time_in_force") or "Day", "price_effect": ticket.get("price_effect"),
        "quantity": ticket.get("quantity"), "limit_price": num(ticket.get("price")),
        "submitted_at": utc_text(at), "trade_date_et": et_date(at),
        "buying_power_change_usd": num(result.get("buying_power_change")),
        "margin_requirement_usd": num(result.get("margin_requirement")), "fees_usd": num(result.get("fees")),
        "request_json": _json(result.get("payload") or ticket), "response_json": _json(result) if result else None,
        "legs": [{"seq": i, "symbol": _occ(l.get("symbol")) or f"leg-{i}", "action": l.get("action"),
                  "quantity": ticket.get("quantity")}
                 for i, l in enumerate(ticket.get("legs") or [], 1)],
    })
    if broker_id:
        with _lock:
            _order_seen[uid] = (status, 0)  # the orders row already holds this status
        if _fills_seen(order):
            record_order_status(broker_id, order, at=at)
    return uid


@_enabled
def record_order_status(broker_order_id, order: dict | None = None, event: str | None = None, at=None) -> None:
    """Status history of a Tastytrade order (only changes are stored), its legs and fills, time to fill and
    fill vs limit. event='cancel_requested' records a cancel request."""
    if broker_order_id in (None, ""):
        return
    uid = order_uid(broker_order_id)
    order = order or {}
    status = event or order.get("status")
    if not status:
        return
    legs = order.get("legs") or []
    if not event:
        key = (status, _fills_seen(order))
        with _lock:
            if _order_seen.get(uid) == key:
                return
            _order_seen[uid] = key
    leg_rows = []
    for i, leg in enumerate(legs, 1):
        fills = leg.get("fills") or []
        filled = sum(f.get("quantity") or 0 for f in fills)
        leg_rows.append({"seq": i, "symbol": _occ(leg.get("symbol")) or f"leg-{i}", "action": leg.get("action"),
                         "quantity": leg.get("quantity"), "remaining": leg.get("remaining"), "filled": filled,
                         "avg": num(sum((f.get("price") or 0) * (f.get("quantity") or 0) for f in fills) / filled)
                         if filled else None,
                         "fills": [{"fill_seq": j, "quantity": f.get("quantity") or 0, "price": num(f.get("price"))}
                                   for j, f in enumerate(fills, 1) if f.get("price") is not None]})
    _submit("order_status", {
        "uid": uid, "status": str(status)[:32], "event": event, "at": utc_text(at),
        "detail": order.get("reject_reason"), "raw": _json(order) if order else None,
        "net_fill": _net_fill_price(order) if status == "Filled" else None, "legs": leg_rows,
    })


def place_order(trader, ticket: dict, call=None, **ctx) -> dict:
    """trader.place(ticket) (or `call`, e.g. trader.preview) with the order - or its error - recorded.
    The order is placed exactly as before whether or not recording works."""
    fn = call or trader.place
    try:
        result = fn(ticket)
    except Exception as exc:
        record_order(ticket, error=exc, **ctx)
        raise
    record_order(ticket, result, **ctx)
    return result


def track_order(order: dict, cancel: bool = False) -> dict:
    """Record a Tastytrade order summary's status (and a cancel request) and return it unchanged."""
    if isinstance(order, dict):
        if cancel:
            record_order_status(order.get("id"), None, event="cancel_requested")
        record_order_status(order.get("id"), order)
    return order


def track_orders(orders: list) -> list:
    for order in orders or []:
        track_order(order)
    return orders


@_enabled
def record_event(db_path, event_id, level: str, message: str, at=None, scan_uid=None) -> None:
    """The spx_condor.py event log line, linked to the trade it mentions ('condor #N') and the running scan."""
    m = _CONDOR_REF.search(message or "")
    _submit("event", {
        "uid": stable_uid(sqlite_source_uid(db_path), "event", event_id) if event_id else new_uid(),
        "sqlite_event_id": event_id, "trade": trade_uid_for(db_path, m.group(1)) if m else None, "scan": scan_uid,
        "mode": current_mode() if _mode_provider else None, "event_time": utc_text(at), "trade_date_et": et_date(at),
        "level": str(level)[:10], "message": message,
    })


def _control_source(source: str) -> str:
    text = (source or "").lower()
    if text.startswith("slack"):
        return "slack"
    if "cli" in text:
        return "cli"
    if text.startswith("commands"):
        return "commands_file"
    return "auto" if text == "auto" else "other"


@_enabled
def record_control_change(command: str, source: str, applied: bool, error: str | None = None, control=None,
                          at=None) -> None:
    """A trade_control command (stoptrade, pausetrade_30m, ...) with its source and the resulting state."""
    state = control.status() if control is not None else {}
    cooldown = state.get("cooldown_until")
    _submit("control", {
        "uid": new_uid(), "changed_at": utc_text(at), "trade_date_et": et_date(at), "command": str(command)[:40],
        "source": _control_source(source), "source_detail": str(source)[:200], "applied": bool(applied),
        "error": str(error)[:500] if error else None, "trading_enabled": state.get("trading_enabled"),
        "safe_mode": state.get("safe_mode"), "cooldown_until": utc_text(cooldown) if cooldown else None,
        "state_json": json.dumps(state) if state else None,
    })


@_enabled
def record_breaker(db_path, event: str, at, md, day_pnl=None, limit=None, source: str = "engine") -> None:
    """Daily loss breaker trip or reset. A trip's uid comes from its tripped_at, matching the SQLite import."""
    uid = stable_uid(sqlite_source_uid(db_path), "breaker", at) if event == "trip" and isinstance(at, str) \
        else new_uid()
    _submit("breaker", {"uid": uid, "event": event, "event_time": utc_text(at), "trade_date_et": et_date(at),
                        "mode": mode_of(md), "day_pnl_usd": num(day_pnl), "limit_usd": num(limit), "source": source})


# ---------------- command line ----------------
FRAMEWORK_KINDS = {"config", "order", "execution", "trade", "metrics"}


@_enabled
def record_framework(kind: str, data: dict) -> None:
    """Queue one framework row (kind: config, order, execution, trade, metrics) without waiting for MySQL."""
    if kind not in FRAMEWORK_KINDS:
        raise ValueError(f"unknown framework record kind {kind!r}")
    d = dict(data)
    if kind == "order":
        d["submitted_at"], d["updated_at"] = _fw_time(d.get("created_ts")), _fw_time(d.get("updated_ts"))
    elif kind == "execution":
        d["executed_at"] = _fw_time(d.get("ts"))
    elif kind == "trade":
        d["entry_at"], d["exit_at"] = _fw_time(d.get("entry_ts")), _fw_time(d.get("exit_ts"))
        d["exit_date_et"] = et_date(datetime.fromtimestamp(float(d["exit_ts"]), timezone.utc))
    elif kind in ("config", "metrics"):
        d["body"] = _json(scrub(d.get("body")))
    _submit(f"fw_{kind}", d)


def main(argv: list[str]) -> int:
    if argv != ["status"]:
        print("usage: python -m app.models.tradebot_db status   (connect, apply migrations, show row counts)")
        return 2
    settings = connection_settings()
    if not settings["user"]:
        print("MYSQL_USER is not set - add the MYSQL_* settings to .env (see .env.example).")
        return 1
    print(f"Connecting to {describe_target(settings)} as {settings['user']} ...")
    with closing(connect(settings)) as conn:
        applied = run_migrations(conn, log=print)
        print(f"Migrations: {'applied ' + ', '.join(map(str, applied)) if applied else 'up to date'}")
        with conn.cursor() as cur:
            for table in ("strategies", "strategy_versions", "app_runs", "settings_changes", "scans", "scan_checks",
                          "candidates", "trades", "trade_legs", "orders", "order_legs", "fills", "order_events",
                          "position_marks", "events", "control_changes", "daily_breaker"):
                cur.execute(f"SELECT COUNT(*) FROM {table}")
                print(f"  {table:<18} {cur.fetchone()[0]:>8} rows")
    print(f"Pending writes in {PENDING_FILE.name}: {_count_lines(PENDING_FILE)}; "
          f"rejected in {FAILED_FILE.name}: {_count_lines(FAILED_FILE)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
