-- Explicit administration only. Runtime requests never create tables.
CREATE TABLE IF NOT EXISTS provider_response_cache (
    cache_kind VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    cache_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    fetched_at DOUBLE NOT NULL,
    payload JSON NOT NULL,
    PRIMARY KEY (cache_kind, cache_key),
    KEY provider_cache_fetched (fetched_at)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS provider_cache_leases (
    cache_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    owner CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    expires_at DOUBLE NOT NULL,
    PRIMARY KEY (cache_key),
    KEY provider_lease_expiry (expires_at)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS provider_cache_failures (
    provider_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    expires_at DOUBLE NOT NULL,
    kind VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    PRIMARY KEY (provider_key)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS provider_request_slots (
    provider_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    next_allowed DOUBLE NOT NULL,
    PRIMARY KEY (provider_key)
) ENGINE=InnoDB;
