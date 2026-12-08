-- Count every attempted third-party data request. Each event is replay-safe via uid.
CREATE TABLE IF NOT EXISTS api_requests (
    id              BIGINT AUTO_INCREMENT PRIMARY KEY,
    created_at      DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    uid             CHAR(36) NOT NULL,
    provider        VARCHAR(80) NOT NULL,
    request_name    VARCHAR(200) NOT NULL,
    UNIQUE KEY uq_api_requests_uid (uid),
    KEY ix_api_requests_provider_request_time (provider, request_name, created_at),
    KEY ix_api_requests_created_at (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;