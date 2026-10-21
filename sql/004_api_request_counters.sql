-- Replace per-request events with one rolling counter per provider and request type.
CREATE TABLE IF NOT EXISTS api_request_counts (
    id              BIGINT AUTO_INCREMENT PRIMARY KEY,
    created_at      DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    request_key     CHAR(64) NOT NULL,
    provider        VARCHAR(80) NOT NULL,
    request_name    VARCHAR(200) NOT NULL,
    total_requests  BIGINT UNSIGNED NOT NULL DEFAULT 0,
    today_requests  BIGINT UNSIGNED NOT NULL DEFAULT 0,
    today_date      DATE NOT NULL,
    last_request    DATETIME(6) NOT NULL,
    UNIQUE KEY uq_api_request_counts_key (request_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

INSERT IGNORE INTO api_request_counts
    (request_key, provider, request_name, total_requests, today_requests, today_date, last_request)
SELECT SHA2(CONCAT(provider, CHAR(0), request_name), 256), provider, request_name,
       COUNT(*), SUM(created_at >= UTC_DATE()), UTC_DATE(), MAX(created_at)
FROM api_requests
GROUP BY provider, request_name;

DROP TABLE api_requests;