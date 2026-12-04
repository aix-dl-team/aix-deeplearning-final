CREATE TABLE IF NOT EXISTS repo_locks (
    repo_full_name VARCHAR(1024) PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS observed_prs (
    repo_full_name VARCHAR(1024) NOT NULL,
    pr_number BIGINT NOT NULL CHECK (pr_number > 0),
    created_at TIMESTAMP(9) WITH TIME ZONE,
    first_seen_at TIMESTAMP(9) WITH TIME ZONE NOT NULL,
    PRIMARY KEY (repo_full_name, pr_number)
);

CREATE INDEX IF NOT EXISTS observed_prs_created
    ON observed_prs(repo_full_name, created_at);

CREATE TABLE IF NOT EXISTS prediction_log (
    request_id VARCHAR(128) PRIMARY KEY,
    requested_at TIMESTAMP(9) WITH TIME ZONE NOT NULL,
    repo_full_name VARCHAR(1024),
    pr_number BIGINT CHECK (pr_number > 0),
    created_at TIMESTAMP(9) WITH TIME ZONE,
    request_json CLOB NOT NULL,
    features_json CLOB NOT NULL,
    repo_prior_prs BIGINT NOT NULL CHECK (repo_prior_prs >= 0),
    prior_source VARCHAR(32) NOT NULL,
    prior_basis VARCHAR(32) NOT NULL,
    merge_probability DOUBLE PRECISION NOT NULL CHECK (merge_probability >= 0 AND merge_probability <= 1),
    model_version VARCHAR(128) NOT NULL,
    elapsed_ms DOUBLE PRECISION NOT NULL CHECK (elapsed_ms >= 0),
    processing_ms DOUBLE PRECISION NOT NULL CHECK (processing_ms >= 0),
    cache_status VARCHAR(32) NOT NULL,
    cache_key VARCHAR(512),
    actual_result VARCHAR(32)
);

CREATE INDEX IF NOT EXISTS prediction_log_requested
    ON prediction_log(requested_at DESC);

CREATE TABLE IF NOT EXISTS idempotency_locks (
    idempotency_key VARCHAR(128) PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS idempotency_results (
    idempotency_key VARCHAR(128) PRIMARY KEY,
    request_hash CHAR(64) NOT NULL,
    request_id VARCHAR(128) NOT NULL,
    merge_probability DOUBLE PRECISION NOT NULL CHECK (merge_probability >= 0 AND merge_probability <= 1),
    model_version VARCHAR(128) NOT NULL,
    elapsed_ms DOUBLE PRECISION NOT NULL CHECK (elapsed_ms >= 0),
    cache_status VARCHAR(32) NOT NULL,
    processing_ms DOUBLE PRECISION NOT NULL CHECK (processing_ms >= 0),
    completed_at TIMESTAMP(9) WITH TIME ZONE NOT NULL,
    CONSTRAINT idempotency_result_log FOREIGN KEY (request_id) REFERENCES prediction_log(request_id)
);
