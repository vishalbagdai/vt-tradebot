-- 002_views: read-only views for analysis dashboards. Documented in sql/README.md.
-- Closed trades are those with status <> 'open'. A win is realized_pnl_usd > 0, a loss < 0.

-- One row per trade (open or closed) with its strategy, version, scan, orders and key numbers.
CREATE OR REPLACE VIEW v_trade_summary AS
SELECT
    t.id                        AS trade_id,
    t.uid                       AS trade_uid,
    t.sqlite_trade_id,
    s.id                        AS strategy_id,
    s.code                      AS strategy_code,
    s.name                      AS strategy_name,
    t.version_id,
    v.version_no,
    v.label                     AS version_label,
    v.settings_hash,
    v.code_hash,
    t.scan_id,
    t.mode,
    t.broker_validated,
    t.status,
    t.exit_reason,
    t.entry_time,
    t.exit_time,
    t.trade_date_et,
    t.exit_date_et,
    t.days_held,
    t.expiry,
    t.root,
    t.dte_at_entry,
    CASE
        WHEN t.dte_at_entry IS NULL THEN 'unknown'
        WHEN t.dte_at_entry <= 7  THEN '00-07'
        WHEN t.dte_at_entry <= 14 THEN '08-14'
        WHEN t.dte_at_entry <= 21 THEN '15-21'
        WHEN t.dte_at_entry <= 30 THEN '22-30'
        WHEN t.dte_at_entry <= 45 THEN '31-45'
        ELSE '46+'
    END                         AS dte_bucket,
    t.quantity,
    t.long_put_strike,
    t.short_put_strike,
    t.short_call_strike,
    t.long_call_strike,
    t.width,
    t.entry_credit,
    t.entry_credit_usd,
    t.max_risk,
    t.max_risk_usd,
    t.pop,
    t.entry_spot,
    t.entry_vix,
    t.vix_regime,
    t.entry_pct_b,
    t.entry_iv,
    t.profit_target_pct,
    t.profit_target_usd,
    t.stop_loss_enabled,
    t.stop_loss_pct,
    t.stop_loss_basis,
    t.stop_amount_usd,
    t.exit_debit,
    t.exit_debit_usd,
    t.settlement_spot,
    t.realized_pnl_usd,
    t.pnl_pct_of_credit,
    t.pnl_pct_of_max_risk,
    t.max_favorable_pnl_usd,
    t.max_adverse_pnl_usd,
    CASE WHEN t.status = 'open' THEN NULL WHEN t.realized_pnl_usd > 0 THEN 1 ELSE 0 END AS is_win,
    (SELECT o.limit_price FROM orders o WHERE o.trade_id = t.id AND o.purpose = 'open'
      ORDER BY o.id DESC LIMIT 1)                                        AS open_limit_price,
    (SELECT o.avg_fill_price FROM orders o WHERE o.trade_id = t.id AND o.purpose = 'open'
      ORDER BY o.id DESC LIMIT 1)                                        AS open_fill_price,
    (SELECT o.limit_price FROM orders o WHERE o.trade_id = t.id AND o.purpose = 'close'
      AND o.status = 'Filled' ORDER BY o.id DESC LIMIT 1)                AS close_limit_price,
    (SELECT o.avg_fill_price FROM orders o WHERE o.trade_id = t.id AND o.purpose = 'close'
      AND o.status = 'Filled' ORDER BY o.id DESC LIMIT 1)                AS close_fill_price,
    (SELECT COUNT(*) FROM position_marks m WHERE m.trade_id = t.id)      AS marks_recorded
FROM trades t
JOIN strategies s ON s.id = t.strategy_id
LEFT JOIN strategy_versions v ON v.id = t.version_id;

-- Performance by strategy, version and mode (closed trades only).
CREATE OR REPLACE VIEW v_strategy_performance AS
SELECT
    strategy_id,
    strategy_code,
    strategy_name,
    version_id,
    version_no,
    version_label,
    mode,
    COUNT(*)                                                              AS trades,
    SUM(realized_pnl_usd > 0)                                             AS wins,
    SUM(realized_pnl_usd < 0)                                             AS losses,
    ROUND(100 * SUM(realized_pnl_usd > 0) / COUNT(*), 2)                  AS win_rate_pct,
    SUM(realized_pnl_usd)                                                 AS total_pnl_usd,
    ROUND(AVG(realized_pnl_usd), 4)                                       AS avg_pnl_usd,
    ROUND(AVG(CASE WHEN realized_pnl_usd > 0 THEN realized_pnl_usd END), 4) AS avg_win_usd,
    ROUND(AVG(CASE WHEN realized_pnl_usd < 0 THEN realized_pnl_usd END), 4) AS avg_loss_usd,
    ROUND(SUM(CASE WHEN realized_pnl_usd > 0 THEN realized_pnl_usd ELSE 0 END)
          / NULLIF(-SUM(CASE WHEN realized_pnl_usd < 0 THEN realized_pnl_usd ELSE 0 END), 0), 4)
                                                                          AS profit_factor,
    MAX(drawdown_usd)                                                     AS max_drawdown_usd,
    ROUND(100 * SUM(exit_reason = 'stop_loss') / COUNT(*), 2)             AS stop_loss_rate_pct,
    ROUND(AVG(days_held), 4)                                              AS avg_days_held,
    MIN(trade_date_et)                                                    AS first_entry_date,
    MAX(exit_date_et)                                                     AS last_exit_date
FROM (
    SELECT c.*, GREATEST(0, MAX(c.cum_pnl) OVER w) - c.cum_pnl AS drawdown_usd
    FROM (
        SELECT ts.*,
               SUM(ts.realized_pnl_usd) OVER (PARTITION BY ts.strategy_id, ts.version_id, ts.mode
                                              ORDER BY ts.exit_time, ts.trade_id) AS cum_pnl
        FROM v_trade_summary ts
        WHERE ts.status <> 'open'
    ) c
    WINDOW w AS (PARTITION BY c.strategy_id, c.version_id, c.mode ORDER BY c.exit_time, c.trade_id)
) d
GROUP BY strategy_id, strategy_code, strategy_name, version_id, version_no, version_label, mode;

-- The same statistics by VIX regime, DTE bucket and exit reason (closed trades only).
CREATE OR REPLACE VIEW v_performance_by_regime AS
SELECT
    strategy_id,
    strategy_code,
    mode,
    COALESCE(vix_regime, 'unknown')                                       AS vix_regime,
    dte_bucket,
    exit_reason,
    COUNT(*)                                                              AS trades,
    SUM(realized_pnl_usd > 0)                                             AS wins,
    SUM(realized_pnl_usd < 0)                                             AS losses,
    ROUND(100 * SUM(realized_pnl_usd > 0) / COUNT(*), 2)                  AS win_rate_pct,
    SUM(realized_pnl_usd)                                                 AS total_pnl_usd,
    ROUND(AVG(realized_pnl_usd), 4)                                       AS avg_pnl_usd,
    ROUND(AVG(CASE WHEN realized_pnl_usd > 0 THEN realized_pnl_usd END), 4) AS avg_win_usd,
    ROUND(AVG(CASE WHEN realized_pnl_usd < 0 THEN realized_pnl_usd END), 4) AS avg_loss_usd,
    ROUND(SUM(CASE WHEN realized_pnl_usd > 0 THEN realized_pnl_usd ELSE 0 END)
          / NULLIF(-SUM(CASE WHEN realized_pnl_usd < 0 THEN realized_pnl_usd ELSE 0 END), 0), 4)
                                                                          AS profit_factor,
    MAX(drawdown_usd)                                                     AS max_drawdown_usd,
    ROUND(100 * SUM(exit_reason = 'stop_loss') / COUNT(*), 2)             AS stop_loss_rate_pct,
    ROUND(AVG(days_held), 4)                                              AS avg_days_held
FROM (
    SELECT c.*, GREATEST(0, MAX(c.cum_pnl) OVER w) - c.cum_pnl AS drawdown_usd
    FROM (
        SELECT ts.*,
               SUM(ts.realized_pnl_usd) OVER (PARTITION BY ts.strategy_id, ts.mode, ts.vix_regime,
                                                           ts.dte_bucket, ts.exit_reason
                                              ORDER BY ts.exit_time, ts.trade_id) AS cum_pnl
        FROM v_trade_summary ts
        WHERE ts.status <> 'open'
    ) c
    WINDOW w AS (PARTITION BY c.strategy_id, c.mode, c.vix_regime, c.dte_bucket, c.exit_reason
                 ORDER BY c.exit_time, c.trade_id)
) d
GROUP BY strategy_id, strategy_code, mode, COALESCE(vix_regime, 'unknown'), dte_bucket, exit_reason;

-- How often each entry-checklist gate failed, per ISO week (Monday start), strategy, mode and scan type.
CREATE OR REPLACE VIEW v_gate_blockers AS
SELECT
    s.strategy_id,
    st.code                                                               AS strategy_code,
    s.mode,
    s.scan_type,
    DATE_SUB(s.trade_date_et, INTERVAL WEEKDAY(s.trade_date_et) DAY)      AS week_start,
    c.check_name,
    COUNT(*)                                                              AS times_failed,
    SUM(s.first_failed_check = c.check_name)                              AS times_first_blocker,
    wk.scans                                                              AS scans_in_week,
    ROUND(100 * COUNT(*) / wk.scans, 2)                                   AS pct_of_scans
FROM scan_checks c
JOIN scans s       ON s.id = c.scan_id
JOIN strategies st ON st.id = s.strategy_id
JOIN (
    SELECT strategy_id, mode, scan_type,
           DATE_SUB(trade_date_et, INTERVAL WEEKDAY(trade_date_et) DAY) AS week_start,
           COUNT(*) AS scans
    FROM scans
    GROUP BY strategy_id, mode, scan_type, DATE_SUB(trade_date_et, INTERVAL WEEKDAY(trade_date_et) DAY)
) wk ON wk.strategy_id = s.strategy_id AND wk.mode = s.mode AND wk.scan_type = s.scan_type
    AND wk.week_start = DATE_SUB(s.trade_date_et, INTERVAL WEEKDAY(s.trade_date_et) DAY)
WHERE c.passed = 0
GROUP BY s.strategy_id, st.code, s.mode, s.scan_type,
         DATE_SUB(s.trade_date_et, INTERVAL WEEKDAY(s.trade_date_et) DAY), c.check_name, wk.scans;

-- Realized P&L per US/Eastern exit date and mode (all strategies), with a running total per mode.
CREATE OR REPLACE VIEW v_daily_pnl AS
SELECT
    d.mode,
    d.pnl_date_et,
    d.trades_closed,
    d.wins,
    d.losses,
    d.realized_pnl_usd,
    SUM(d.realized_pnl_usd) OVER (PARTITION BY d.mode ORDER BY d.pnl_date_et) AS running_pnl_usd
FROM (
    SELECT mode,
           exit_date_et                AS pnl_date_et,
           COUNT(*)                    AS trades_closed,
           SUM(realized_pnl_usd > 0)   AS wins,
           SUM(realized_pnl_usd < 0)   AS losses,
           SUM(realized_pnl_usd)       AS realized_pnl_usd
    FROM trades
    WHERE status <> 'open' AND exit_date_et IS NOT NULL
    GROUP BY mode, exit_date_et
) d;
