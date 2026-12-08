#!/usr/bin/env python3
"""One-time copy of everything already in spx_condor.db (SQLite) into the MySQL trade database.

Safe to run any number of times, even while the dashboard is running: trades and events get the same uids
the live recorder gives them (derived from their SQLite ids), so rows already in MySQL are skipped, not
duplicated. spx_condor.db is only read (apart from the one 'mysql_source_uid' key tradebot_db keeps in its
state table).

What is copied:
    trades   -> trades + trade_legs (status, exit and P&L included). The settings in force at entry were
                not stored in SQLite, so imported trades link to a version labelled "Imported from
                spx_condor.db (settings unknown)" and their stop/target columns are blank.
    events   -> events (SQLite keeps only the last 500)
    breaker  -> daily_breaker (only a breaker that is tripped right now; past trips weren't kept)

Usage:  python -m scripts.import_sqlite_to_mysql [--db path\\to\\spx_condor.db]
Needs the MYSQL_* settings in .env (see .env.example).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from app.models import tradebot_db as tdb
from app.services.spx_condor import DB_FILE, EXIT_LABELS

IMPORT_LABEL = "Imported from spx_condor.db (settings unknown)"
REASON_FOR_LABEL = {label: key for key, label in EXIT_LABELS.items()}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def import_version_op() -> dict:
    return {"op": "version", "run": None, "data": {
        "uid": tdb.stable_uid("version", tdb.STRATEGY_CODE, "imported-from-sqlite"), "at": tdb.utc_text(),
        "settings_json": json.dumps({"note": "trades copied from spx_condor.db; settings at entry were not recorded"}),
        "settings_hash": _sha("imported-from-sqlite"), "code_file": tdb.STRATEGY_SCRIPT.name,
        "code_hash": _sha("unknown"), "git_commit": None, "git_dirty": None, "label": IMPORT_LABEL}}


def trade_ops(db_path: Path, row: dict, version: str) -> list[dict]:
    pos = dict(row)
    pos["symbols"] = json.loads(pos["symbols"] or "{}")
    uid = tdb.trade_uid_for(db_path, pos["id"])
    qty, credit, risk = pos["quantity"], pos["entry_credit"], pos["max_risk"]
    strikes = {"cs": pos["kc_s"], "cl": pos["kc_l"], "ps": pos["kp_s"], "pl": pos["kp_l"]}
    width = max(pos["kc_l"] - pos["kc_s"], pos["kp_s"] - pos["kp_l"]) if None not in strikes.values() else None
    legs = [{"role": tdb.LEG_ROLES[k], "symbol": tdb._occ(pos["symbols"].get(k)), "option_type": "C" if k[0] == "c" else "P",
             "strike": tdb.num(strikes[k], 2), "open_action": tdb.OPEN_ACTIONS[k], "close_action": tdb.CLOSE_ACTIONS[k],
             "quantity": qty} for k in tdb.LEGS if pos["symbols"].get(k)]
    ops = [{"op": "trade_open", "run": None, "data": {
        "uid": uid, "sqlite_trade_id": pos["id"], "version": version, "mode": tdb.mode_of(bool(pos["is_live"])),
        "mode_label": pos["mode"], "broker_validated": "DRY_RUN" in (pos["mode"] or ""),
        "broker_open_order_id": pos["open_order_id"], "entry_time": tdb.utc_text(pos["opened_at"]),
        "trade_date_et": tdb.et_date(pos["opened_at"]), "expiry": pos["expiry"], "root": pos["root"],
        "dte_at_entry": pos["dte_at_entry"], "quantity": qty,
        **{f"{tdb.LEG_ROLES[k]}_strike": tdb.num(strikes[k], 2) for k in tdb.LEGS},
        "width": tdb.num(width, 2), "entry_credit": tdb.num(credit), "entry_credit_usd": tdb.num(credit * tdb.MULT * qty),
        "max_risk": tdb.num(risk), "max_risk_usd": tdb.num(risk * tdb.MULT * qty) if risk is not None else None,
        "pop": tdb.num(pos["pop"], 6), "entry_spot": tdb.num(pos["entry_spot"]), "entry_vix": tdb.num(pos["entry_vix"]),
        "entry_pct_b": tdb.num(pos["entry_pct_b"], 6), "vix_regime": tdb.regime_code(pos["regime"]),
        "regime_label": pos["regime"], "legs": legs}}]
    if pos["status"] != "open" and pos["closed_at"]:
        reason = REASON_FOR_LABEL.get(pos["exit_reason"])
        data = tdb.close_data(uid, pos, pos["exit_debit"] or 0.0, reason, pos["realized_pnl"] or 0.0, pos["closed_at"],
                              pos["close_order_id"])
        data["status"] = pos["status"]  # SQLite's own status wins over the one implied by the reason
        ops.append({"op": "trade_close", "run": None, "data": data})
    return ops


def event_op(db_path: Path, row: dict) -> dict:
    m = tdb._CONDOR_REF.search(row["message"] or "")
    return {"op": "event", "run": None, "data": {
        "uid": tdb.stable_uid(tdb.sqlite_source_uid(db_path), "event", row["id"]), "sqlite_event_id": row["id"],
        "trade": tdb.trade_uid_for(db_path, m.group(1)) if m else None, "scan": None, "mode": None,
        "event_time": tdb.utc_text(row["ts"]), "trade_date_et": tdb.et_date(row["ts"]), "level": row["level"],
        "message": row["message"]}}


def build_ops(db_path: Path) -> list[dict]:
    """Every write needed to mirror the SQLite file, oldest first."""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        trades = [dict(r) for r in conn.execute("SELECT * FROM trades ORDER BY id")] if "trades" in tables else []
        events = [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY id")] if "events" in tables else []
        breaker = None
        if "state" in tables:
            row = conn.execute("SELECT value FROM state WHERE key='breaker'").fetchone()
            breaker = json.loads(row[0]) if row else None
    version = import_version_op()
    ops = [version]
    for t in trades:
        ops += trade_ops(db_path, t, version["data"]["uid"])
    ops += [event_op(db_path, e) for e in events]
    if breaker and breaker.get("tripped_at"):
        last_mode = tdb.mode_of(bool(trades[-1]["is_live"])) if trades else "paper"
        ops.append({"op": "breaker", "run": None, "data": {
            "uid": tdb.stable_uid(tdb.sqlite_source_uid(db_path), "breaker", breaker["tripped_at"]), "event": "trip",
            "event_time": tdb.utc_text(breaker["tripped_at"]), "trade_date_et": tdb.et_date(breaker["tripped_at"]),
            "mode": last_mode, "day_pnl_usd": tdb.num(breaker.get("day_pnl")), "limit_usd": tdb.num(breaker.get("limit")),
            "source": "import"}})
    return ops


def _counts(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT (SELECT COUNT(*) FROM trades WHERE sqlite_trade_id IS NOT NULL), "
                    "(SELECT COUNT(*) FROM events WHERE sqlite_event_id IS NOT NULL), "
                    "(SELECT COUNT(*) FROM daily_breaker)")
        trades, events, breaker = cur.fetchone()
    return {"trades": trades, "events": events, "breaker": breaker}


def import_sqlite(db_path: Path, conn, log=print) -> dict:
    """Copy db_path into MySQL over `conn` (migrations are applied first). Returns rows added per table."""
    db_path = Path(db_path)
    if not db_path.is_file():
        raise FileNotFoundError(f"{db_path} not found")
    tdb.run_migrations(conn, log=log)
    before = _counts(conn)
    ops = build_ops(db_path)
    for op in ops:
        tdb.apply_op(conn, op)
    after = _counts(conn)
    added = {k: after[k] - before[k] for k in after}
    log(f"Read {sum(o['op'] == 'trade_open' for o in ops)} trade(s) and {sum(o['op'] == 'event' for o in ops)} "
        f"event(s) from {db_path.name}. Added: {added['trades']} trade(s), {added['events']} event(s), "
        f"{added['breaker']} breaker row(s); everything else was already in MySQL.")
    return added


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description="Copy spx_condor.db into the MySQL trade database (safe to re-run).")
    p.add_argument("--db", type=Path, default=DB_FILE, help=f"SQLite file (default {DB_FILE.name})")
    args = p.parse_args(argv)
    settings = tdb.connection_settings()
    if not settings["user"]:
        print("MYSQL_USER is not set - add the MYSQL_* settings to .env (see .env.example).")
        return 1
    print(f"Importing {args.db} into {tdb.describe_target(settings)} ...")
    with closing(tdb.connect(settings)) as conn:
        import_sqlite(args.db, conn)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
