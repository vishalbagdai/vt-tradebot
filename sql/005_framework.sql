-- Trading framework (app/services/framework): orders, executions, trades, metrics and configuration snapshots
-- for every framework strategy, in backtest, paper and live mode. Written by tradebot_db.record_framework().
-- Conventions as in sql/README.md: UTC DATETIME(6), id + created_at, a client-side uid for idempotent replays.

CREATE TABLE IF NOT EXISTS fw_configurations (
    id              BIGINT AUTO_INCREMENT PRIMARY KEY,
    created_at      DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    config_hash     CHAR(16) NOT NULL,
    name            VARCHAR(100) NOT NULL,
    kind            VARCHAR(40) NOT NULL,
    body            JSON NOT NULL,
    UNIQUE KEY uq_fw_configurations_hash (config_hash)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS fw_orders (
    id              BIGINT AUTO_INCREMENT PRIMARY KEY,
    created_at      DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    uid             VARCHAR(64) NOT NULL,
    client_id       VARCHAR(255) NOT NULL,
    strategy        VARCHAR(100) NOT NULL,
    mode            ENUM('backtest', 'paper', 'live') NOT NULL,
    symbol          VARCHAR(20) NOT NULL,
    side            ENUM('buy', 'sell') NOT NULL,
    quantity        INT NOT NULL,
    order_type      VARCHAR(20) NOT NULL,
    intent          ENUM('entry', 'exit') NOT NULL,
    limit_price     DECIMAL(14,4) NULL,
    stop_price      DECIMAL(14,4) NULL,
    status          VARCHAR(20) NOT NULL,
    filled_quantity INT NOT NULL DEFAULT 0,
    avg_fill_price  DECIMAL(14,4) NULL,
    broker_order_id VARCHAR(64) NULL,
    reason          TEXT NULL,
    reject_reason   TEXT NULL,
    submitted_at    DATETIME(6) NULL,
    updated_at      DATETIME(6) NULL,
    UNIQUE KEY uq_fw_orders_uid (uid),
    UNIQUE KEY uq_fw_orders_client_id (client_id),
    KEY ix_fw_orders_strategy (strategy, submitted_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS fw_executions (
    id              BIGINT AUTO_INCREMENT PRIMARY KEY,
    created_at      DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    uid             VARCHAR(64) NOT NULL,
    order_uid       VARCHAR(64) NOT NULL,
    strategy        VARCHAR(100) NOT NULL,
    mode            ENUM('backtest', 'paper', 'live') NOT NULL,
    symbol          VARCHAR(20) NOT NULL,
    side            ENUM('buy', 'sell') NOT NULL,
    quantity        INT NOT NULL,
    price           DECIMAL(14,4) NOT NULL,
    commission_usd  DECIMAL(14,4) NOT NULL DEFAULT 0,
    slippage        DECIMAL(14,6) NOT NULL DEFAULT 0,
    intent          ENUM('entry', 'exit') NOT NULL,
    executed_at     DATETIME(6) NOT NULL,
    UNIQUE KEY uq_fw_executions_uid (uid),
    KEY ix_fw_executions_order (order_uid)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS fw_trades (
    id              BIGINT AUTO_INCREMENT PRIMARY KEY,
    created_at      DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    uid             VARCHAR(64) NOT NULL,
    strategy        VARCHAR(100) NOT NULL,
    mode            ENUM('backtest', 'paper', 'live') NOT NULL,
    symbol          VARCHAR(20) NOT NULL,
    side            ENUM('long', 'short') NOT NULL,
    quantity        INT NOT NULL,
    entry_at        DATETIME(6) NOT NULL,
    entry_price     DECIMAL(14,4) NOT NULL,
    exit_at         DATETIME(6) NOT NULL,
    exit_price      DECIMAL(14,4) NOT NULL,
    exit_date_et    DATE NOT NULL,
    pnl_usd         DECIMAL(14,4) NOT NULL,
    commission_usd  DECIMAL(14,4) NOT NULL DEFAULT 0,
    r_multiple      DECIMAL(10,4) NULL,
    bars_held       INT NOT NULL DEFAULT 0,
    mae_usd         DECIMAL(14,4) NULL,
    mfe_usd         DECIMAL(14,4) NULL,
    entry_reason    TEXT NULL,
    exit_reason     TEXT NULL,
    UNIQUE KEY uq_fw_trades_uid (uid),
    KEY ix_fw_trades_strategy (strategy, exit_at),
    KEY ix_fw_trades_exit_date (exit_date_et)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS fw_metrics (
    id              BIGINT AUTO_INCREMENT PRIMARY KEY,
    created_at      DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    kind            VARCHAR(40) NOT NULL,
    name            VARCHAR(100) NOT NULL,
    config_hash     CHAR(16) NULL,
    mode            VARCHAR(10) NULL,
    body            JSON NOT NULL,
    KEY ix_fw_metrics_kind (kind, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE OR REPLACE VIEW v_fw_strategy_performance AS
SELECT strategy,
       mode,
       COUNT(*)                                        AS trades,
       SUM(pnl_usd > 0)                                AS wins,
       ROUND(100 * SUM(pnl_usd > 0) / COUNT(*), 1)     AS win_rate_pct,
       ROUND(SUM(pnl_usd), 2)                          AS net_pnl_usd,
       ROUND(AVG(pnl_usd), 2)                          AS avg_trade_usd,
       ROUND(AVG(r_multiple), 3)                       AS avg_r,
       ROUND(SUM(CASE WHEN pnl_usd > 0 THEN pnl_usd ELSE 0 END)
             / NULLIF(-SUM(CASE WHEN pnl_usd < 0 THEN pnl_usd ELSE 0 END), 0), 3) AS profit_factor,
       MIN(entry_at)                                   AS first_trade_at,
       MAX(exit_at)                                    AS last_trade_at
FROM fw_trades
GROUP BY strategy, mode;
