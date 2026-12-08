"""Tests for tradebot_db.py (the MySQL trade database). Run: python -m unittest tests.test_tradebot_db -v

The unit tests need no MySQL: a fake connection records every statement and can be switched "down" (or made
to hang) like a stopped server. The engine gets the same synthetic chain, clock and fake Tastytrade client as
test_spx_condor.py.

MySQLIntegrationTests runs only when MYSQL_TEST_DATABASE is set (with MYSQL_USER / MYSQL_PASSWORD, and
MYSQL_HOST / MYSQL_PORT if not the defaults). It DROPS and recreates that database - never point it at data
you want to keep. It refuses to run against MYSQL_DATABASE or 'tradebot'.
"""

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import timedelta
from functools import partial
from pathlib import Path

for _name in ("TASTY_CLIENT_ID", "TASTY_CLIENT_SECRET", "TASTY_REFRESH_TOKEN", "FINNHUB_API_KEY",
              "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_ALLOWED_USERS"):
    os.environ.setdefault(_name, "test-placeholder")

import pymysql  # noqa: E402

from app.services import spx_condor as sc  # noqa: E402
from app.services import spx_settings  # noqa: E402
from app.models import tradebot_db  # noqa: E402
from tests.test_spx_condor import NOW, FakeMarket, FakeTrader, quotes_at, settings  # noqa: E402
from app.services.trade_control import TradeControl, run_commands  # noqa: E402


class FakeDB:
    """Stands in for a MySQL server. Statements become visible on commit, like a transaction."""

    def __init__(self):
        self.down = False       # connects and statements fail like a stopped server
        self.delay = 0.0        # seconds each connect hangs first
        self.reject = None      # statements starting with this raise an IntegrityError (a data problem)
        self.statements = []    # (normalised sql, args) of committed statements
        self.migrations = {}
        self.lock = threading.Lock()

    def connect(self):
        if self.delay:
            time.sleep(self.delay)
        if self.down:
            raise pymysql.err.OperationalError(2003, "Can't connect to MySQL server on 'localhost' (10061)")
        return FakeConnection(self)

    def inserts(self, table):
        with self.lock:
            return [a for s, a in self.statements if s.startswith(f"INSERT INTO {table} ")]

    def matching(self, prefix):
        with self.lock:
            return [a for s, a in self.statements if s.startswith(prefix)]

    def index(self, prefix):
        with self.lock:
            return next(i for i, (s, _) in enumerate(self.statements) if s.startswith(prefix))


class FakeConnection:
    def __init__(self, db):
        self.db, self.pending = db, []

    def cursor(self):
        return FakeCursor(self)

    def ping(self, reconnect=True):
        if self.db.down:
            raise pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query")

    def commit(self):
        with self.db.lock:
            self.db.statements += self.pending
        self.pending = []

    def rollback(self):
        self.pending = []

    def close(self):
        pass


class FakeCursor:
    def __init__(self, conn):
        self.conn, self.rows = conn, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args=None):
        db = self.conn.db
        if db.down:
            raise pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query")
        text = " ".join(sql.split())
        if db.reject and text.startswith(db.reject):
            raise pymysql.err.IntegrityError(1048, "Column 'trade_id' cannot be null")
        self.rows = []
        if text.startswith("SELECT version, checksum FROM schema_migrations"):
            self.rows = list(db.migrations.items())
        elif text.startswith("SELECT provider, request_name, total_requests,"):
            self.description = [(name,) for name in ("provider", "request_name", "total_requests",
                                                       "today_requests", "last_request")]
            self.rows = [("Twelve Data", "GET /ema", 12, 3, "2026-10-02 14:30:00")]
        elif text.startswith("INSERT INTO schema_migrations"):
            db.migrations[args[0]] = args[2]
        self.conn.pending.append((text, args))
        return 1

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else (1,)


def wait_for(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


class RecorderTestCase(unittest.TestCase):
    """Recording on, into a FakeDB, with an engine on a temporary SQLite file."""

    retry_seconds = 0.05

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.fake = FakeDB()
        self.alerts = []
        self.start_recorder()
        self.addCleanup(tradebot_db.set_mode_provider, None)
        self.s = settings()
        self.now = NOW
        self.market = FakeMarket()
        self.trader = FakeTrader(self.market.df)
        self.engine = sc.SpxCondorEngine(self.trader, TradeControl(state_file=None, notify=lambda m: None),
                                         db_path=self.dir / "t.db", market=self.market, notify=lambda m: None,
                                         settings_loader=lambda: self.s, now=lambda: self.now, sleep=lambda _: None)

    def start_recorder(self):
        tradebot_db.init(connect_fn=self.fake.connect, pending_file=self.dir / "pending.jsonl",
                         failed_file=self.dir / "failed.jsonl", notify=self.alerts.append,
                         retry_seconds=self.retry_seconds, alert_seconds=600, wait=2)
        self.addCleanup(tradebot_db.shutdown, 1)

    def flush(self):
        self.assertTrue(tradebot_db.flush(5), "writer did not drain its queue")


class PaperLiveFlagTests(RecorderTestCase):
    def test_paper_trade_is_recorded_as_paper(self):
        res = self.engine.scan(execute=True)
        self.assertTrue(res["opened"], res)
        self.engine.leg_quotes = lambda syms, require_live=False: (quotes_at(0.5), "test")
        self.engine.check_position()  # profit target -> closed
        self.flush()
        trade = self.fake.inserts("trades")[0]
        self.assertEqual(trade["mode"], "paper")
        self.assertFalse(trade["broker_validated"])
        self.assertEqual(trade["sqlite_trade_id"], res["opened"])
        self.assertEqual(trade["stop_loss_basis"], self.s["SPX_STOP_LOSS_BASIS"])
        scan = self.fake.inserts("scans")[0]
        self.assertEqual((scan["mode"], scan["scan_type"]), ("paper", "execute"))
        self.assertEqual(len(self.fake.inserts("trade_legs")), 4)
        self.assertEqual(self.fake.inserts("orders"), [])  # paper mode sends nothing to Tastytrade
        close = self.fake.matching("UPDATE trades SET status")[0]
        self.assertEqual((close["status"], close["exit_reason"]), ("closed", "profit_target"))
        self.assertGreater(close["realized_pnl_usd"], 0)
        # The scan row is written before the trade that links to it.
        self.assertLess(self.fake.index("INSERT INTO scans "), self.fake.index("INSERT INTO trades "))

    def test_live_trade_and_orders_are_recorded_as_live(self):
        self.s = settings(SPX_LIVE=True)
        self.trader.configured, self.trader.dry_run = True, False
        self.assertTrue(self.engine.scan(execute=True)["opened"])
        self.flush()
        self.assertEqual(self.fake.inserts("trades")[0]["mode"], "live")
        self.assertEqual(self.fake.inserts("scans")[0]["mode"], "live")
        order = self.fake.inserts("orders")[0]
        self.assertEqual((order["mode"], order["is_dry_run"], order["purpose"]), ("live", False, "open"))
        self.assertEqual(order["broker_order_id"], "43")
        filled = [a for a in self.fake.matching("UPDATE orders SET status") if a["status"] == "Filled"]
        self.assertEqual(len(filled), 1)
        self.assertEqual(len(self.fake.inserts("fills")), 4)
        link = self.fake.matching("UPDATE orders SET trade_id")[0]
        self.assertEqual(link["open_order"], order["uid"])

    def test_dry_run_validated_trade_is_paper(self):
        self.s = settings(SPX_LIVE=True)
        self.trader.configured = True  # DRY_RUN stays on: validated, not sent
        self.assertTrue(self.engine.scan(execute=True)["opened"])
        self.flush()
        trade = self.fake.inserts("trades")[0]
        self.assertEqual(trade["mode"], "paper")
        self.assertTrue(trade["broker_validated"])
        order = self.fake.inserts("orders")[0]
        self.assertEqual((order["mode"], order["is_dry_run"], order["status"]), ("paper", True, "dry_run_ok"))
        self.assertEqual(self.fake.matching("UPDATE orders SET trade_id")[0]["open_order"], order["uid"])

    def test_manual_orders_blocked_and_rejected(self):
        ticket = {"legs": [{"symbol": "SPXW260930C07840000", "action": "Buy to Open"}], "quantity": 1,
                  "price": 1.5, "price_effect": "Debit"}
        tradebot_db.record_order(ticket, source="manual", purpose="manual", mode="live",
                                 blocked="trading is stopped (send resumetrade)")

        class Rejected(Exception):
            messages = ["Insufficient buying power"]

        class Broker:
            def place(self, t):
                raise Rejected("Tastytrade 422")
        with self.assertRaises(Rejected):
            tradebot_db.place_order(Broker(), ticket, source="manual", purpose="manual", mode="paper")
        self.flush()
        blocked, rejected = self.fake.inserts("orders")
        self.assertEqual((blocked["status"], blocked["mode"]), ("blocked", "live"))
        self.assertIn("stopped", blocked["block_reason"])
        self.assertEqual((rejected["status"], rejected["reject_reason"]), ("rejected", "Insufficient buying power"))

    def test_preview_scan_is_recorded_with_checks_and_candidate(self):
        self.engine.scan(execute=False)
        self.flush()
        scan = self.fake.inserts("scans")[0]
        self.assertEqual((scan["scan_type"], scan["outcome"]), ("preview", "would_trade"))
        self.assertEqual(scan["vix_regime"], "calm")
        self.assertEqual(len(self.fake.inserts("scan_checks")), 10)
        self.assertEqual(self.fake.inserts("candidates")[0]["short_call_strike"], 7840.0)


class OutageTests(RecorderTestCase):
    retry_seconds = 0.5
    def test_outage_queues_writes_and_trading_continues(self):
        self.fake.down, self.fake.delay = True, 1.0  # a hung server: every connect takes 1s, then fails
        started = time.monotonic()
        res = self.engine.scan(execute=True)
        self.engine.leg_quotes = lambda syms, require_live=False: (quotes_at(3.0), "test")
        self.engine.check_position()
        self.assertLess(time.monotonic() - started, 0.5, "trading waited on the database")
        self.assertTrue(res["opened"])
        self.assertIsNotNone(self.engine.open_position())  # the trade is in SQLite as usual

        self.assertTrue(wait_for(lambda: tradebot_db.status()["state"] == "unavailable"))
        self.flush()
        pending = tradebot_db.status()["pending"]
        self.assertGreater(pending, 3)
        self.assertEqual(len((self.dir / "pending.jsonl").read_text().splitlines()), pending)
        self.assertIn("UNAVAILABLE", tradebot_db.status_line())
        time.sleep(1.5)  # more failed retries...
        self.assertEqual(len(self.alerts), 1, self.alerts)  # ...but only one Slack alert

        self.fake.down, self.fake.delay = False, 0.0
        self.assertTrue(wait_for(lambda: tradebot_db.status()["pending"] == 0))
        self.assertTrue(tradebot_db.status()["connected"])
        self.assertFalse((self.dir / "pending.jsonl").exists())
        self.assertEqual(len(self.fake.inserts("trades")), 1)
        self.assertLess(self.fake.index("INSERT INTO scans "), self.fake.index("INSERT INTO trades "))
        self.assertLess(self.fake.index("INSERT INTO trades "), self.fake.index("INSERT INTO position_marks "))
        self.assertEqual(len(self.alerts), 1)  # the recovery notice waits out the 10-minute limit too

    def test_pending_writes_survive_a_restart(self):
        self.fake.down = True
        self.engine.scan(execute=False)
        self.assertTrue(wait_for(lambda: tradebot_db.status()["state"] == "unavailable"))
        self.flush()
        tradebot_db.shutdown(1)
        self.assertTrue((self.dir / "pending.jsonl").exists())
        self.fake.down = False
        self.start_recorder()
        self.assertTrue(wait_for(lambda: tradebot_db.status()["pending"] == 0))
        self.assertEqual(len(self.fake.inserts("scans")), 1)

    def test_only_connection_problems_are_retried(self):
        err = pymysql.err
        for exc in (err.OperationalError(2003, "Can't connect"), err.OperationalError(2013, "Lost connection"),
                    err.OperationalError(1205, "Lock wait timeout"), err.OperationalError(1045, "Access denied"),
                    err.InterfaceError(0, ""), ConnectionResetError(), tradebot_db.MigrationError("x")):
            self.assertTrue(tradebot_db.is_transient(exc), exc)
        for exc in (err.OperationalError(1052, "Column 'id' in field list is ambiguous"),
                    err.IntegrityError(1048, "Column cannot be null"), err.ProgrammingError(1064, "syntax"),
                    err.DataError(1406, "Data too long"), ValueError("bad")):
            self.assertFalse(tradebot_db.is_transient(exc), exc)

    def test_rejected_write_is_set_aside(self):
        self.fake.reject = "INSERT INTO events "
        self.engine.scan(execute=True)
        self.flush()
        self.assertTrue(wait_for(lambda: tradebot_db.status()["failed"] >= 1))
        self.assertEqual(tradebot_db.status()["pending"], 0)  # the rest went through
        self.assertEqual(len(self.fake.inserts("trades")), 1)
        failed = json.loads((self.dir / "failed.jsonl").read_text().splitlines()[0])
        self.assertIn("IntegrityError", failed["error"])


class MigrationTests(unittest.TestCase):
    def test_runner_is_idempotent(self):
        fake = FakeDB()
        conn = fake.connect()
        self.assertEqual(tradebot_db.run_migrations(conn, log=lambda m: None), [1, 2, 3, 4, 5])
        created = len(fake.matching("CREATE TABLE IF NOT EXISTS trades"))
        views = len(fake.matching("CREATE OR REPLACE VIEW"))
        self.assertEqual((created, views), (1, 6))
        self.assertEqual(tradebot_db.run_migrations(conn, log=lambda m: None), [])
        self.assertEqual(len(fake.matching("CREATE TABLE IF NOT EXISTS trades")), 1)
        self.assertEqual(len(fake.matching("CREATE OR REPLACE VIEW")), 6)

    def test_only_new_files_are_applied(self):
        fake = FakeDB()
        conn = fake.connect()
        tradebot_db.run_migrations(conn, log=lambda m: None)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        for f in tradebot_db.SQL_DIR.glob("*.sql"):
            shutil.copy(f, tmp)
        (tmp / "006_note.sql").write_text("ALTER TABLE trades ADD COLUMN note TEXT NULL;\n", encoding="utf-8")
        self.assertEqual(tradebot_db.run_migrations(conn, sql_dir=tmp, log=lambda m: None), [6])
        self.assertEqual(tradebot_db.run_migrations(conn, sql_dir=tmp, log=lambda m: None), [])

    def test_split_sql(self):
        text = "-- a comment; with a semicolon\nCREATE TABLE t (c TEXT COMMENT 'a;b'); # tail;\nSELECT 1;\n"
        self.assertEqual(tradebot_db.split_sql(text), ["CREATE TABLE t (c TEXT COMMENT 'a;b')", "SELECT 1"])

    def test_schema_conventions(self):
        """Every table has id + created_at; money, price and strike columns use the agreed DECIMAL types."""
        text = (tradebot_db.SQL_DIR / "001_init.sql").read_text(encoding="utf-8")
        for stmt in tradebot_db.split_sql(text):
            if not stmt.startswith("CREATE TABLE"):
                continue
            table = stmt.split()[5]
            self.assertIn("id BIGINT AUTO_INCREMENT PRIMARY KEY", " ".join(stmt.split()), table)
            self.assertIn("created_at DATETIME(6)", " ".join(stmt.split()), table)
            for line in stmt.splitlines():
                parts = line.split()
                if len(parts) < 2 or parts[0].isupper():
                    continue
                col, kind = parts[0], parts[1]
                if col.endswith("_usd"):
                    self.assertEqual(kind, "DECIMAL(14,4)", f"{table}.{col}")
                elif col.endswith("_strike") or col == "strike":
                    self.assertEqual(kind, "DECIMAL(10,2)", f"{table}.{col}")
                elif col.endswith(("_at", "_time")) or col == "cooldown_until":
                    self.assertEqual(kind, "DATETIME(6)", f"{table}.{col}")
                elif col.endswith("_price") or col in ("entry_credit", "exit_debit", "mid_credit", "worst_credit"):
                    self.assertEqual(kind, "DECIMAL(12,4)", f"{table}.{col}")
                elif col == "mode":
                    self.assertTrue(kind.startswith("ENUM('paper',"), f"{table}.{col}")


class VersionTests(RecorderTestCase):
    def test_version_changes_when_settings_change(self):
        base = settings()
        self.assertEqual(tradebot_db.version_uid(base), tradebot_db.version_uid(dict(base)))
        self.assertNotEqual(tradebot_db.version_uid(base), tradebot_db.version_uid(settings(SPX_STOP_LOSS_PCT=0.3)))
        # On/off switches and int-vs-float spellings are not a new version.
        self.assertEqual(tradebot_db.version_uid(base),
                         tradebot_db.version_uid({**base, "SPX_ENGINE_ENABLED": not base["SPX_ENGINE_ENABLED"],
                                                  "SPX_LIVE": not base["SPX_LIVE"]}))
        self.assertEqual(tradebot_db.version_uid({**base, "SPX_VIX_LOW": 15}),
                         tradebot_db.version_uid({**base, "SPX_VIX_LOW": 15.0}))
        # So does a change to the strategy's code.
        self.assertNotEqual(tradebot_db.version_uid(base, "a" * 64), tradebot_db.version_uid(base, "b" * 64))

    def test_one_version_row_per_distinct_settings(self):
        a, b = settings(), settings(SPX_PROFIT_TARGET_PCT=0.6)
        uids = {tradebot_db.ensure_version(a), tradebot_db.ensure_version(a), tradebot_db.ensure_version(b)}
        self.flush()
        rows = self.fake.inserts("strategy_versions")
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["uid"] for r in rows}, uids)
        self.assertEqual(json.loads(rows[1]["settings_json"])["SPX_PROFIT_TARGET_PCT"], 0.6)

    def test_trades_link_to_the_version_that_opened_them(self):
        self.engine.scan(execute=True)
        self.flush()
        self.assertEqual(self.fake.inserts("trades")[0]["version"], tradebot_db.version_uid(self.s))

    def test_settings_page_changes_and_reset_are_audited(self):
        path = self.dir / "s.json"
        spx_settings.save({"SPX_STOP_LOSS_PCT": "0.3", "SPX_SHORT_DELTA": 0.16}, path)
        spx_settings.reset(path)
        self.flush()
        change, reset = self.fake.inserts("settings_changes")
        self.assertEqual((change["key"], change["old"], change["new"], change["change_type"]),
                         ("SPX_STOP_LOSS_PCT", "0.2", "0.3", "change"))
        self.assertEqual((reset["key"], reset["change_type"], reset["source"]),
                         ("SPX_STOP_LOSS_PCT", "reset", "strategy_page"))
        self.assertEqual(change["mode"], "paper")


class OtherRecordTests(RecorderTestCase):
    def test_api_request_is_recorded(self):
        tradebot_db.record_api_request("Twelve Data", "GET /ema")
        tradebot_db.record_api_request("Twelve Data", "GET /ema")
        self.flush()
        increments = self.fake.inserts("api_request_counts")
        self.assertEqual(len(increments), 2)
        self.assertTrue(all((r["provider"], r["request_name"]) == ("Twelve Data", "GET /ema")
                            for r in increments))
        self.assertTrue(all("uid" not in r for r in increments))
        self.assertIn("total_requests = total_requests + 1",
                      next(sql for sql, _ in self.fake.statements
                          if sql.startswith("INSERT INTO api_request_counts ")))

    def test_api_request_counts_reads_rolling_counter_values(self):
        self.assertEqual(tradebot_db.api_request_counts(), [{
            "provider": "Twelve Data", "request_name": "GET /ema", "total_requests": 12,
            "today_requests": 3, "last_request": "2026-10-02 14:30:00",
        }])

    def test_control_commands_recorded_with_source_and_state(self):
        control = TradeControl(state_file=None, notify=lambda m: None)
        run_commands(control, ["stoptrade", "bogus"], source="Slack, <@U01ABC>")
        self.flush()
        ok, bad = self.fake.inserts("control_changes")
        self.assertEqual((ok["command"], ok["source"], ok["applied"], ok["trading_enabled"]),
                         ("stoptrade", "slack", True, False))
        self.assertEqual((bad["command"], bad["applied"]), ("bogus", False))
        self.assertIn("unknown command", bad["error"])

    def test_position_marks_are_throttled(self):
        self.engine.scan(execute=True)
        pos = self.engine.open_position()
        ev = {"pnl_mid": -10.0, "worst_debit": 3.0, "mid_debit": 2.9, "stop_breached": False, "breaches": 0,
              "action": None, "source": "test"}
        at = self.now
        for i in range(5):  # same state within a minute -> one row
            tradebot_db.record_mark(self.engine.db_path, pos, {**ev, "pnl_mid": -10.0 - i}, {}, at + timedelta(seconds=i))
        tradebot_db.record_mark(self.engine.db_path, pos, {**ev, "stop_breached": True, "breaches": 1}, {},
                                at + timedelta(seconds=10))  # something changed -> a row
        tradebot_db.record_mark(self.engine.db_path, pos, {**ev, "stop_breached": True, "breaches": 1, "pnl_mid": 50.0},
                                {}, at + timedelta(seconds=75))  # a minute later -> a row
        self.flush()
        marks = self.fake.inserts("position_marks")
        self.assertEqual(len(marks), 3)
        extremes = self.fake.matching("UPDATE trades SET max_favorable_pnl_usd")[-1]
        self.assertEqual((extremes["mfe"], extremes["mae"]), (50.0, -14.0))  # best/worst seen on every check

    def test_events_link_to_their_trade(self):
        trade_id = self.engine.scan(execute=True)["opened"]
        self.flush()
        opened = [e for e in self.fake.inserts("events") if "Opened condor" in e["message"]][0]
        self.assertEqual(opened["trade"], tradebot_db.trade_uid(self.engine.db_path, trade_id))
        self.assertEqual(opened["sqlite_event_id"], 1)

    def test_secrets_are_never_stored(self):
        ticket = {"legs": [], "quantity": 1, "price": 1, "price_effect": "Debit", "refresh_token": "SECRET-1"}
        result = {"dry_run": True, "errors": [], "raw": {"session-token": "SECRET-2", "Authorization": "SECRET-3"}}
        tradebot_db.record_order(ticket, result, source="manual", purpose="manual", mode="paper")
        self.flush()
        text = json.dumps(self.fake.statements, default=str)
        for secret in ("SECRET-1", "SECRET-2", "SECRET-3"):
            self.assertNotIn(secret, text)

    def test_breaker_trip_and_reset(self):
        self.engine._trip_breaker(-2000.0, self.s)
        self.engine.reset_breaker()
        self.flush()
        trip, reset = self.fake.inserts("daily_breaker")
        self.assertEqual((trip["event"], trip["day_pnl_usd"], trip["mode"]), ("trip", -2000.0, "paper"))
        self.assertEqual((reset["event"], reset["source"]), ("reset", "strategy_page"))

    def test_recording_off_is_a_no_op(self):
        tradebot_db.shutdown(1)
        before = len(self.fake.statements)
        self.assertIsNone(tradebot_db.ensure_version(settings()))
        self.assertFalse(tradebot_db.status()["enabled"])
        self.assertTrue(self.engine.scan(execute=True)["opened"])
        self.assertEqual(len(self.fake.statements), before)


@unittest.skipUnless(os.environ.get("MYSQL_TEST_DATABASE"), "set MYSQL_TEST_DATABASE to run against a real MySQL")
class MySQLIntegrationTests(RecorderTestCase):
    def start_recorder(self):
        name = os.environ["MYSQL_TEST_DATABASE"]
        if name in (os.environ.get("MYSQL_DATABASE") or "tradebot", "tradebot"):
            self.skipTest("MYSQL_TEST_DATABASE must not be the real trade database")
        self.db_settings = tradebot_db.connection_settings(name)
        with closing(tradebot_db.connect(self.db_settings)) as conn, conn.cursor() as cur:
            cur.execute(f"DROP DATABASE `{name}`")  # connect() created it; start from nothing
        tradebot_db.init(connect_fn=partial(tradebot_db.connect, self.db_settings),
                         pending_file=self.dir / "pending.jsonl", failed_file=self.dir / "failed.jsonl",
                         notify=self.alerts.append, wait=10)
        self.addCleanup(tradebot_db.shutdown, 2)

    def query(self, sql):
        with closing(tradebot_db.connect(self.db_settings)) as conn, conn.cursor(pymysql.cursors.DictCursor) as cur:
            cur.execute(sql)
            return list(cur.fetchall())

    def test_end_to_end(self):
        import import_sqlite_to_mysql
        self.assertTrue(tradebot_db.status()["connected"], tradebot_db.status())
        tradebot_db.start_run(self.trader, self.s, app="integration test")
        self.engine.scan(execute=False)
        self.engine.scan(execute=True)
        self.engine.leg_quotes = lambda syms, require_live=False: (quotes_at(3.2), "test")
        self.engine.check_position()
        self.engine.leg_quotes = lambda syms, require_live=False: (quotes_at(0.5), "test")
        self.engine.check_position()  # profit target
        self.s = settings(SPX_LIVE=True)
        self.trader.configured, self.trader.dry_run = True, False
        del self.engine.leg_quotes  # the entry uses the chain's quotes
        self.assertTrue(self.engine.scan(execute=True)["opened"])
        self.engine.leg_quotes = lambda syms, require_live=False: (quotes_at(0.5), "test")
        self.engine.check_position()  # live close at the profit target
        spx_settings.save({"SPX_STOP_LOSS_PCT": 0.25}, self.dir / "s.json")
        run_commands(TradeControl(state_file=None, notify=lambda m: None), ["pausetrade_30m"], "commands.json")
        tradebot_db.end_run()
        self.flush()
        self.assertEqual(tradebot_db.status()["pending"], 0, tradebot_db.status())
        self.assertEqual(tradebot_db.status()["failed"], 0, (self.dir / "failed.jsonl").read_text()
                         if (self.dir / "failed.jsonl").exists() else "")

        trades = self.query("SELECT * FROM v_trade_summary ORDER BY trade_id")
        self.assertEqual([t["mode"] for t in trades], ["paper", "live"])
        self.assertEqual([t["exit_reason"] for t in trades], ["profit_target", "profit_target"])
        self.assertIsNotNone(trades[0]["max_adverse_pnl_usd"])
        self.assertIsNotNone(trades[1]["open_fill_price"])
        self.assertEqual(self.query("SELECT COUNT(*) AS n FROM trade_legs")[0]["n"], 8)
        self.assertEqual(self.query("SELECT COUNT(*) AS n FROM fills")[0]["n"], 8)
        order = self.query("SELECT * FROM orders WHERE purpose = 'open'")[0]
        self.assertEqual((order["status"], order["mode"]), ("Filled", "live"))
        self.assertIsNotNone(order["seconds_to_fill"])
        perf = self.query("SELECT * FROM v_strategy_performance ORDER BY mode")
        self.assertEqual([(p["mode"], p["trades"], p["wins"]) for p in perf], [("paper", 1, 1), ("live", 1, 1)])
        self.assertTrue(self.query("SELECT * FROM v_daily_pnl"))
        self.assertTrue(self.query("SELECT * FROM v_performance_by_regime"))
        self.assertEqual(self.query("SELECT COUNT(*) AS n FROM scans")[0]["n"], 3)
        self.assertEqual(self.query("SELECT * FROM v_gate_blockers"), [])  # every check passed
        self.assertEqual(self.query("SELECT source FROM control_changes")[0]["source"], "commands_file")
        self.assertEqual(self.query("SELECT COUNT(*) AS n FROM settings_changes")[0]["n"], 1)
        self.assertIsNotNone(self.query("SELECT stopped_at FROM app_runs")[0]["stopped_at"])

        # Migrations and the SQLite import are both safe to run again.
        with closing(tradebot_db.connect(self.db_settings)) as conn:
            self.assertEqual(tradebot_db.run_migrations(conn, log=lambda m: None), [])
            added = import_sqlite_to_mysql.import_sqlite(self.engine.db_path, conn, log=lambda m: None)
            self.assertEqual(added["trades"], 0)
            self.assertEqual(added["events"], 0)
            self.assertEqual(import_sqlite_to_mysql.import_sqlite(self.engine.db_path, conn, log=lambda m: None),
                             {"trades": 0, "events": 0, "breaker": 0})

    def test_import_from_sqlite_only(self):
        """Trades made while recording was off are copied once, however often the import runs."""
        import import_sqlite_to_mysql
        tradebot_db.shutdown(2)  # recording off while trading
        self.engine.scan(execute=True)
        self.engine.leg_quotes = lambda syms, require_live=False: (quotes_at(9.5), "test")
        self.s = settings(SPX_STOP_LOSS_CONFIRM_CHECKS=1)
        self.engine.check_position()  # stop loss
        with closing(tradebot_db.connect(self.db_settings)) as conn:
            first = import_sqlite_to_mysql.import_sqlite(self.engine.db_path, conn, log=lambda m: None)
            second = import_sqlite_to_mysql.import_sqlite(self.engine.db_path, conn, log=lambda m: None)
        self.assertEqual(first["trades"], 1)
        self.assertGreater(first["events"], 0)
        self.assertEqual(second, {"trades": 0, "events": 0, "breaker": 0})
        t = self.query("SELECT * FROM v_trade_summary")[0]
        self.assertEqual((t["status"], t["exit_reason"], t["version_label"]),
                         ("stopped", "stop_loss", import_sqlite_to_mysql.IMPORT_LABEL))
        self.assertLess(t["realized_pnl_usd"], 0)


if __name__ == "__main__":
    unittest.main()
