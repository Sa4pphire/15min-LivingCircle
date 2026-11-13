-- Derived immutable read models. Install explicitly, never on requests.
CREATE TABLE IF NOT EXISTS region_read_models (
    region_id VARCHAR(80) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    version_id CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    model_version INT NOT NULL,
    ready BOOLEAN NOT NULL DEFAULT FALSE,
    model_sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    model_bytes LONGBLOB NOT NULL,
    created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (region_id, version_id, model_version),
    CONSTRAINT read_models_version_fk FOREIGN KEY (region_id, version_id)
        REFERENCES region_versions (region_id, version_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS region_graph_chunks (
    region_id VARCHAR(80) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    version_id CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    model_version INT NOT NULL,
    cell_x INT NOT NULL,
    cell_y INT NOT NULL,
    sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    payload LONGBLOB NOT NULL,
    PRIMARY KEY (region_id, version_id, model_version, cell_x, cell_y),
    CONSTRAINT graph_chunks_model_fk FOREIGN KEY (region_id, version_id, model_version)
        REFERENCES region_read_models (region_id, version_id, model_version) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS region_pois (
    region_id VARCHAR(80) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    version_id CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    model_version INT NOT NULL,
    source_ordinal INT NOT NULL,
    uid_sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    cell_x INT NOT NULL,
    cell_y INT NOT NULL,
    x_meters DOUBLE NOT NULL,
    y_meters DOUBLE NOT NULL,
    poi_rank TINYINT UNSIGNED NOT NULL,
    category_mask BIGINT UNSIGNED NOT NULL,
    sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    payload LONGBLOB NOT NULL,
    PRIMARY KEY (region_id, version_id, model_version, source_ordinal),
    UNIQUE KEY region_poi_uid (region_id, version_id, model_version, uid_sha256),
    KEY region_poi_cell (region_id, version_id, model_version, cell_x, cell_y, poi_rank),
    CONSTRAINT pois_model_fk FOREIGN KEY (region_id, version_id, model_version)
        REFERENCES region_read_models (region_id, version_id, model_version) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
